"""Exceptions shared by DAQ devices."""

# TODO: Consider using a single interface for the errors instead of concrete classes. That should give us more flexibility for the future

class DAQError(Exception):
    """Base class for DAQForge errors."""


class InvalidStateError(DAQError):
    """The operation is unavailable in the device's current state."""


class InvalidConfigurationError(DAQError, ValueError):
    """The requested configuration is malformed."""


class UnsupportedConfigurationError(DAQError, ValueError):
    """The device cannot support the requested configuration."""


class AcquisitionError(DAQError):
    """The device failed during acquisition."""


class AcquisitionTimeoutError(AcquisitionError, TimeoutError):
    """The requested scans did not arrive within the timeout."""


class DataLossError(AcquisitionError):
    """One or more scans were lost."""


class OverrunError(DataLossError):
    """The acquisition buffer was overwritten."""
