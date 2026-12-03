from typing import Protocol, Self

from .models import AcquisitionConfig, DeviceCapabilities, DeviceInfo, DeviceState
from .stream import SampleBatch, StreamInfo


class DAQDevice(Protocol):
    """Synchronous analog input interface for hardware and simulated devices."""

    @property
    def state(self) -> DeviceState: ...

    @property
    def info(self) -> DeviceInfo:
        """Identify the connected device."""
        ...

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Describe the connected device's analog inputs."""
        ...

    @property
    def stream(self) -> StreamInfo:
        """Describe the configured stream."""
        ...

    def connect(self) -> None: ...

    def validate(self, config: AcquisitionConfig) -> None:
        """Check a configuration without changing the device state."""
        ...

    def configure(self, config: AcquisitionConfig) -> StreamInfo:
        """Apply the configuration and return the actual stream settings."""
        ...

    def start(self) -> None:
        """Start acquisition and reset the scan index to zero."""
        ...

    def read(self, n_scans: int, timeout_s: float) -> SampleBatch:
        """Return exactly n_scans within timeout_s, or raise a DAQError."""
        ...

    def stop(self) -> None:
        """Stop a running stream or return immediately when already CONFIGURED.

        An adapter that enters FAULTED needs to try and stop acquisition itself.
        The caller releases a faulted device with disconnect().
        """
        ...

    def disconnect(self) -> None: ...

    def __enter__(self) -> Self:
        """Connect and return the device."""
        ...

    def __exit__(self, *exc_info: object) -> None:
        """Disconnect the device."""
        ...
