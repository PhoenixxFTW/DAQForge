"""Exceptions shared by DAQ devices and acquisition sessions."""

# TODO: Consider using a single interface for the errors instead of concrete classes. That should give us more flexibility for the future

class DAQError(Exception):
    """Base class for DAQForge errors."""


class InvalidStateError(DAQError):
    """The operation is unavailable in the device's current state."""


class InvalidConfigurationError(DAQError, ValueError):
    """The requested configuration is malformed."""


class UnsupportedConfigurationError(DAQError, ValueError):
    """The device cannot support the requested configuration."""


class DeviceConnectionError(DAQError):
    """The device connection failed."""


class DeviceDisconnectedError(DeviceConnectionError):
    """The device connection was lost during acquisition."""


class AcquisitionError(DAQError):
    """The device failed during acquisition."""


class AcquisitionTimeoutError(AcquisitionError, TimeoutError):
    """The requested scans did not arrive within the timeout."""


class DataLossError(AcquisitionError):
    """One or more scans were lost."""


class OverrunError(DataLossError):
    """The acquisition buffer was overwritten."""


class DiscontinuityError(DataLossError):
    """A batch starts at a different scan index than expected."""

    def __init__(self, expected_index: int, actual_index: int) -> None:
        self.expected_index = expected_index
        self.actual_index = actual_index
        super().__init__(f"Expected scan index {expected_index}, received {actual_index}.")


class RecordingError(DAQError):
    """A recording could not be written or read."""
