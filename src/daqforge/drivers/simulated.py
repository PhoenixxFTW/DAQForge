"""An unpaced analog-input device for development and tests."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from time import perf_counter_ns
from typing import Protocol, Self

import numpy as np
from numpy.typing import NDArray

from daqforge.core.device import DAQDevice
from daqforge.core.errors import InvalidStateError, UnsupportedConfigurationError
from daqforge.core.models import (
    AcquisitionConfig,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    DeviceState,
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


class SimulatedDevice(DAQDevice):
    """Generate scans immediately using the supplied device capabilities."""

    def __init__(
        self,
        device_info: DeviceInfo,
        capabilities: DeviceCapabilities,
        *,
        signals: Mapping[str, Signal] | None = None,
    ) -> None:
        self._device_info = device_info
        self._capabilities = capabilities
        self._signals = dict(signals) if signals is not None else {}
        self._default_signal = Counter()
        self._state = DeviceState.DISCONNECTED
        self._stream_info: StreamInfo | None = None
        self._next_index = 0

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
            channel_skew_s=None,
            clock=ClockSource.SIMULATED,
            max_read_scans=65_536,
        )
        self._stream_info = stream
        self._state = DeviceState.CONFIGURED
        return stream

    def start(self) -> None:
        self._require_state(DeviceState.CONFIGURED)
        self._next_index = 0
        self._state = DeviceState.RUNNING

    def read(self, n_scans: int, timeout_s: float) -> SampleBatch:
        """Generate a batch immediately. No simulated time needs to elapse."""
        self._require_state(DeviceState.RUNNING)
        stream = self.stream
        if not 1 <= n_scans <= stream.max_read_scans:
            raise ValueError(f"n_scans must be between 1 and {stream.max_read_scans}.")
        if not isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("timeout_s must be finite and nonnegative.")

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
