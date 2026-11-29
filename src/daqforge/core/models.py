"""Device identity, capabilities, and requested settings."""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite

from .errors import InvalidConfigurationError

"""
Device State enum. Used to indicate the current state of a given device.
"""
class DeviceState(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    CONFIGURED = "configured"
    RUNNING = "running"
    FAULTED = "faulted"


"""
The current input mode of a given channel.
"""
class InputMode(StrEnum):
    SINGLE_ENDED = "single_ended"
    DIFFERENTIAL = "differential"

"""
The kind of sampling to use.
"""
class SamplingKind(StrEnum):
    SIMULTANEOUS = "simultaneous"
    MULTIPLEXED = "multiplexed"

"""
The source of the clock used to trigger scans.
"""
class ClockSource(StrEnum):
    INTERNAL = "internal"
    EXTERNAL = "external"
    SIMULATED = "simulated"


"""
Device identity information.
"""
@dataclass(frozen=True, slots=True, kw_only=True)
class DeviceInfo:
    name: str
    vendor: str
    model: str
    serial_number: str
    driver: str
    firmware: str | None = None
    software: tuple[tuple[str, str], ...] = ()


"""
A voltage range that can be applied to a channel.
"""
@dataclass(frozen=True, slots=True)
class VoltageRange:
    low_v: float
    high_v: float

    def __post_init__(self) -> None:
        if not (isfinite(self.low_v) and isfinite(self.high_v) and self.low_v < self.high_v):
            raise InvalidConfigurationError("Voltage range needs finite, increasing limits.")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalogInputChannelSpec:
    id: str
    input_modes: frozenset[InputMode]


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalogInputCapabilities:
    channels: tuple[AnalogInputChannelSpec, ...]
    ranges: tuple[VoltageRange, ...]
    resolution_bits: int
    sampling: SamplingKind
    min_scan_rate_hz: float
    max_scan_rate_hz: float
    max_aggregate_rate_hz: float | None
    clock_sources: frozenset[ClockSource]


@dataclass(frozen=True, slots=True, kw_only=True)
class DeviceCapabilities:
    analog_input: AnalogInputCapabilities


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelConfig:
    id: str
    range: VoltageRange
    name: str | None = None
    input_mode: InputMode = InputMode.SINGLE_ENDED


@dataclass(frozen=True, slots=True, kw_only=True)
class AcquisitionConfig:
    """Requested settings. Channel order determines the order of each scan."""

    channels: tuple[ChannelConfig, ...]
    scan_rate_hz: float
    clock: ClockSource = ClockSource.INTERNAL

    def __post_init__(self) -> None:
        if not self.channels:
            raise InvalidConfigurationError("At least one input channel is required.")
        if not isfinite(self.scan_rate_hz) or self.scan_rate_hz <= 0:
            raise InvalidConfigurationError("Scan rate must be finite and positive.")
