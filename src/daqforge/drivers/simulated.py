"""An unpaced analog-input device for development and tests."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from math import isfinite, tau
from time import perf_counter_ns
from typing import Protocol, Self

import numpy as np
from numpy.typing import NDArray

from daqforge.core.device import DAQDevice
from daqforge.core.errors import (
    AcquisitionTimeoutError,
    DeviceDisconnectedError,
    InvalidConfigurationError,
    InvalidStateError,
    OverrunError,
    UnsupportedConfigurationError,
)
from daqforge.core.models import (
    AcquisitionConfig,
    AnalogInputCapabilities,
    AnalogInputChannelSpec,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    DeviceState,
    InputMode,
    SamplingKind,
    VoltageRange,
)
from daqforge.core.stream import ChannelInfo, SampleBatch, StreamInfo


class Signal(Protocol):
    def samples(self, first_index: int, n_scans: int, scan_rate_hz: float) -> NDArray[np.float64]: ...


@dataclass(frozen=True, slots=True)
class Counter:
    """Generate one value per scan from the absolute scan index."""

    step_v: float = 1.0

    def samples(self, first_index: int, n_scans: int, scan_rate_hz: float) -> NDArray[np.float64]:
        return np.arange(first_index, first_index + n_scans, dtype=np.float64) * self.step_v


@dataclass(frozen=True, slots=True)
class Constant:
    """Hold a fixed voltage."""

    volts: float

    def samples(self, first_index: int, n_scans: int, scan_rate_hz: float) -> NDArray[np.float64]:
        return np.full(n_scans, self.volts, dtype=np.float64)


@dataclass(frozen=True, slots=True)
class Sine:
    """A sine wave evaluated at the nominal time of each scan index."""

    freq_hz: float
    amplitude_v: float = 1.0
    offset_v: float = 0.0

    def samples(self, first_index: int, n_scans: int, scan_rate_hz: float) -> NDArray[np.float64]:
        indices = np.arange(first_index, first_index + n_scans, dtype=np.float64)
        phase = tau * self.freq_hz * indices / scan_rate_hz
        return self.offset_v + self.amplitude_v * np.sin(phase)


_GOLDEN_GAMMA = np.uint64(0x9E3779B97F4A7C15)
_MIX_1 = np.uint64(0xBF58476D1CE4E5B9)
_MIX_2 = np.uint64(0x94D049BB133111EB)


def _splitmix64(values: NDArray[np.uint64]) -> NDArray[np.uint64]:
    # uint64 array arithmetic wraps modulo 2**64, which is what the mixer needs.
    z = values + _GOLDEN_GAMMA
    z = (z ^ (z >> np.uint64(30))) * _MIX_1
    z = (z ^ (z >> np.uint64(27))) * _MIX_2
    return z ^ (z >> np.uint64(31))


@dataclass(frozen=True, slots=True)
class Noise:
    """Gaussian noise that depends only on the scan index and the seed.

    Batch size never changes a value, so continuity tests can check every sample.
    """

    std_v: float = 1.0
    seed: int = 0

    def samples(self, first_index: int, n_scans: int, scan_rate_hz: float) -> NDArray[np.float64]:
        indices = np.arange(first_index, first_index + n_scans, dtype=np.uint64)
        key = _splitmix64(np.array([self.seed], dtype=np.uint64))[0]
        first = _splitmix64(indices ^ key)
        second = _splitmix64(first)
        # Map the top 53 bits to (0, 1] and (0, 1) for a Box-Muller transform.
        radius_u = ((first >> np.uint64(11)).astype(np.float64) + 1.0) / 2.0**53
        angle_u = (second >> np.uint64(11)).astype(np.float64) / 2.0**53
        return self.std_v * np.sqrt(-2.0 * np.log(radius_u)) * np.cos(tau * angle_u)


@dataclass(frozen=True, slots=True)
class OverrunAt:
    """Raise OverrunError on the first read that reaches scan_index and fault the device."""

    scan_index: int

    def __post_init__(self) -> None:
        _require_scan_index(self.scan_index)


@dataclass(frozen=True, slots=True)
class DisconnectAt:
    """Raise DeviceDisconnectedError on the first read that reaches scan_index and fault the device."""

    scan_index: int

    def __post_init__(self) -> None:
        _require_scan_index(self.scan_index)


@dataclass(frozen=True, slots=True)
class StallAt:
    """Deliver nothing for `seconds` once a read reaches scan_index.

    The stall uses virtual time: each read raises AcquisitionTimeoutError and uses up its
    timeout, until the stall is over. The device stays running.
    """

    scan_index: int
    seconds: float

    def __post_init__(self) -> None:
        _require_scan_index(self.scan_index)
        if not isfinite(self.seconds) or self.seconds <= 0:
            raise InvalidConfigurationError("Stall seconds must be finite and positive.")


@dataclass(frozen=True, slots=True)
class GapAt:
    """Silently skip n_scans scans on the first read that reaches scan_index.

    This breaks the device contract on purpose, to test that sessions detect gaps.
    """

    scan_index: int
    n_scans: int

    def __post_init__(self) -> None:
        _require_scan_index(self.scan_index)
        if self.n_scans < 1:
            raise InvalidConfigurationError("A gap needs at least one scan.")


Fault = OverrunAt | DisconnectAt | StallAt | GapAt


def _require_scan_index(scan_index: int) -> None:
    if scan_index < 0:
        raise InvalidConfigurationError("scan_index must be nonnegative.")


@dataclass(frozen=True, slots=True)
class SimulatorProfile:
    """The capabilities a simulated device advertises."""

    name: str
    capabilities: DeviceCapabilities


_VOLTAGE_RANGES = (
    VoltageRange(-10.0, 10.0),
    VoltageRange(-5.0, 5.0),
    VoltageRange(0.0, 10.0),
    VoltageRange(0.0, 5.0),
)

# Advertised figures from the design brief. Unverified until the hardware probe (M0) runs.
USB1808X_ADVERTISED = SimulatorProfile(
    name="USB1808X_ADVERTISED",
    capabilities=DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=tuple(
                AnalogInputChannelSpec(id=f"ai{column}", input_modes=frozenset(InputMode))
                for column in range(8)
            ),
            ranges=_VOLTAGE_RANGES,
            resolution_bits=18,
            sampling=SamplingKind.SIMULTANEOUS,
            min_scan_rate_hz=0.01,
            max_scan_rate_hz=200_000.0,
            max_aggregate_rate_hz=None,
            clock_sources=frozenset({ClockSource.INTERNAL}),
        )
    ),
)

# A multiplexed device whose rate limit is shared by all channels, like the USB-1608GX-2AO.
MULTIPLEXED_16 = SimulatorProfile(
    name="MULTIPLEXED_16",
    capabilities=DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=tuple(
                AnalogInputChannelSpec(
                    id=f"ai{column}", input_modes=frozenset({InputMode.SINGLE_ENDED})
                )
                for column in range(16)
            ),
            ranges=_VOLTAGE_RANGES[:2],
            resolution_bits=16,
            sampling=SamplingKind.MULTIPLEXED,
            min_scan_rate_hz=0.01,
            max_scan_rate_hz=500_000.0,
            max_aggregate_rate_hz=500_000.0,
            clock_sources=frozenset({ClockSource.INTERNAL}),
        )
    ),
)


class SimulatedDevice(DAQDevice):
    """Generate scans immediately using the supplied device capabilities."""

    def __init__(
        self,
        device_info: DeviceInfo,
        capabilities: DeviceCapabilities,
        *,
        signals: Mapping[str, Signal] | None = None,
        faults: Sequence[Fault] = (),
    ) -> None:
        self._device_info = device_info
        self._capabilities = capabilities
        self._signals = dict(signals) if signals is not None else {}
        # Faults trigger in scan order. They re-arm every time the device starts.
        self._faults = tuple(sorted(faults, key=lambda fault: fault.scan_index))
        self._pending: list[tuple[int, Fault]] = []
        self._stall_left: dict[int, float] = {}
        self._default_signal = Counter()
        self._state = DeviceState.DISCONNECTED
        self._stream_info: StreamInfo | None = None
        self._next_index = 0

    @classmethod
    def from_profile(
        cls,
        profile: SimulatorProfile = USB1808X_ADVERTISED,
        *,
        serial: str = "SIM-0001",
        signals: Mapping[str, Signal] | None = None,
        faults: Sequence[Fault] = (),
    ) -> Self:
        info = DeviceInfo(
            name="DAQForge simulator",
            vendor="DAQForge",
            model="simulated",
            serial_number=serial,
            driver="simulated",
        )
        return cls(info, profile.capabilities, signals=signals, faults=faults)

    @property
    def state(self) -> DeviceState:
        return self._state

    @property
    def info(self) -> DeviceInfo:
        return self._device_info

    @property
    def capabilities(self) -> DeviceCapabilities:
        return self._capabilities

    @property
    def stream(self) -> StreamInfo:
        # For now, I havent added any streaming to this but that should be coming next. We want to be able to test an actual stream and display it
        if self._stream_info is None:
            raise InvalidStateError("Configure the device before accessing its stream.")
        return self._stream_info

    def _require_state(self, *allowed: DeviceState) -> None:
        if self.state not in allowed:
            raise InvalidStateError(f"Device is {self.state}. Expected {', '.join(allowed)}.")

    def connect(self) -> None:
        # Ensure that we're in the disconnected state before connecting. # TODO Maybe throw an error here or cleanup?
        self._require_state(DeviceState.DISCONNECTED)
        self._state = DeviceState.CONNECTED

    def validate(self, config: AcquisitionConfig) -> None:
        self._require_state(DeviceState.CONNECTED, DeviceState.CONFIGURED)
        analog = self.capabilities.analog_input
        # Dictionary of channel specs with the channel ID as the key
        channels = {channel.id: channel for channel in analog.channels}
        # All channel ids must be unique
        ids = [channel.id for channel in config.channels]
        if len(set(ids)) != len(ids):
            raise UnsupportedConfigurationError("Channel IDs must be unique.")

        # Loop over every channel in the config and make sure that channel is supported by the device. #TODO Realistically this could be part of an abstraction
        for channel in config.channels:
            spec = channels.get(channel.id)
            if spec is None:
                raise UnsupportedConfigurationError(f"Unknown input channel {channel.id!r}.")
            if channel.input_mode not in spec.input_modes:
                raise UnsupportedConfigurationError(f"Unsupported input mode for {channel.id!r}.")
            if channel.range not in analog.ranges:
                raise UnsupportedConfigurationError(f"Unsupported voltage range for {channel.id!r}.")

        max_rate = analog.max_scan_rate_hz
        if analog.max_aggregate_rate_hz is not None:
            max_rate = min(max_rate, analog.max_aggregate_rate_hz / len(ids))
        if not analog.min_scan_rate_hz <= config.scan_rate_hz <= max_rate:
            raise UnsupportedConfigurationError("Scan rate is outside the supported limits.")
        if config.clock not in analog.clock_sources or config.clock == ClockSource.EXTERNAL:
            raise UnsupportedConfigurationError("The simulator does not support the requested clock.")

    def configure(self, config: AcquisitionConfig) -> StreamInfo:
        self.validate(config)
        stream = StreamInfo(
            device=self.info,
            channels=tuple(
                ChannelInfo(
                    column=column,
                    id=channel.id,
                    name=channel.id if channel.name is None else channel.name,
                    unit="V",
                    range=channel.range,
                    input_mode=channel.input_mode,
                )
                for column, channel in enumerate(config.channels)
            ),
            requested_scan_rate_hz=config.scan_rate_hz,
            scan_rate_hz=config.scan_rate_hz,
            sampling=self.capabilities.analog_input.sampling,
            channel_skew_s=self._channel_skew(len(config.channels)),
            clock=ClockSource.SIMULATED,
            max_read_scans=65_536,
        )
        self._stream_info = stream
        self._state = DeviceState.CONFIGURED
        return stream

    def _channel_skew(self, n_channels: int) -> tuple[float, ...] | None:
        analog = self.capabilities.analog_input
        if analog.sampling != SamplingKind.MULTIPLEXED or analog.max_aggregate_rate_hz is None:
            return None
        # A multiplexed device converts one channel after another at its aggregate rate.
        return tuple(column / analog.max_aggregate_rate_hz for column in range(n_channels))

    def start(self) -> None:
        self._require_state(DeviceState.CONFIGURED)
        self._next_index = 0
        self._pending = list(enumerate(self._faults))
        self._stall_left = {}
        self._state = DeviceState.RUNNING

    def read(self, n_scans: int, timeout_s: float) -> SampleBatch:
        """Generate a batch immediately. No simulated time needs to elapse."""
        self._require_state(DeviceState.RUNNING)
        stream = self.stream
        if not 1 <= n_scans <= stream.max_read_scans:
            raise ValueError(f"n_scans must be between 1 and {stream.max_read_scans}.")
        if not isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("timeout_s must be finite and nonnegative.")

        self._apply_faults(n_scans, timeout_s)

        # Generate the requested number of scans for each channel. The simulator doesn't support timeouts, so we ignore that property.
        # Build a 2D array of shape (n_scans, n_channels) to hold the data. Each column corresponds to a channel in the stream and each row corresponds to a scan
        data = np.empty((n_scans, len(stream.channels)), dtype=np.float64)
        for channel in stream.channels:
            # Grab the signal for this channel (or use default if none is provided) and generate the samples
            signal = self._signals.get(channel.id, self._default_signal)
            samples = signal.samples(self._next_index, n_scans, stream.scan_rate_hz)
            if samples.shape != (n_scans,):
                raise ValueError(f"Signal for {channel.id!r} must return {n_scans} values.")
            data[:, channel.column] = samples

        # Batch the data and update the index for the next read
        batch = SampleBatch(
            stream=stream,
            data=data,
            first_index=self._next_index,
            host_received_ns=perf_counter_ns(),
        )
        self._next_index = batch.next_index
        return batch

    def _apply_faults(self, n_scans: int, timeout_s: float) -> None:
        """Trigger the faults that this read reaches."""
        while self._pending:
            position, fault = self._pending[0]
            if self._next_index + n_scans <= fault.scan_index:
                return
            if isinstance(fault, StallAt):
                left = self._stall_left.get(position, fault.seconds)
                if left > timeout_s:
                    self._stall_left[position] = left - timeout_s
                    raise AcquisitionTimeoutError(
                        f"No scans arrived within {timeout_s} s at scan {self._next_index}."
                    )
            self._pending.pop(0)
            if isinstance(fault, OverrunAt | DisconnectAt):
                self._state = DeviceState.FAULTED
            if isinstance(fault, OverrunAt):
                raise OverrunError(f"Simulated overrun at scan {self._next_index}.")
            if isinstance(fault, DisconnectAt):
                raise DeviceDisconnectedError(f"Simulated disconnect at scan {self._next_index}.")
            if isinstance(fault, GapAt):
                self._next_index += fault.n_scans

    def stop(self) -> None:
        self._require_state(DeviceState.RUNNING, DeviceState.CONFIGURED)
        self._state = DeviceState.CONFIGURED

    def disconnect(self) -> None:
        self._stream_info = None
        self._state = DeviceState.DISCONNECTED

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.disconnect()
