"""Behaviour every DAQDevice must provide. Add a case to DEVICES to cover a new adapter."""

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pytest

from daqforge.core.device import DAQDevice
from daqforge.core.errors import InvalidStateError, UnsupportedConfigurationError
from daqforge.core.models import AcquisitionConfig, ChannelConfig, DeviceState
from daqforge.drivers.simulated import (
    MULTIPLEXED_16,
    USB1808X_ADVERTISED,
    SimulatedDevice,
)


@dataclass(frozen=True)
class DeviceCase:
    id: str
    make: Callable[[], DAQDevice]
    channel_ids: tuple[str, ...]
    scan_rate_hz: float
    too_fast_hz: float


DEVICES = [
    DeviceCase(
        id="simulated-usb1808x",
        make=lambda: SimulatedDevice.from_profile(USB1808X_ADVERTISED),
        channel_ids=("ai7", "ai0", "ai3"),
        scan_rate_hz=1_000.0,
        too_fast_hz=200_001.0,
    ),
    DeviceCase(
        id="simulated-multiplexed",
        make=lambda: SimulatedDevice.from_profile(MULTIPLEXED_16),
        channel_ids=("ai1", "ai0", "ai15", "ai8", "ai2"),
        scan_rate_hz=1_000.0,
        too_fast_hz=100_001.0,
    ),
]


@pytest.fixture(params=DEVICES, ids=lambda case: case.id)
def case(request: pytest.FixtureRequest) -> DeviceCase:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture
def device(case: DeviceCase) -> DAQDevice:
    return case.make()


def state_of(device: DAQDevice) -> DeviceState:
    # A call keeps mypy from reusing the state narrowed by earlier asserts.
    return device.state


def make_config(device: DAQDevice, case: DeviceCase, **changes: object) -> AcquisitionConfig:
    limits = device.capabilities.analog_input.ranges[0]
    settings: dict[str, object] = {
        "channels": tuple(ChannelConfig(id=name, range=limits) for name in case.channel_ids),
        "scan_rate_hz": case.scan_rate_hz,
    }
    settings.update(changes)
    return AcquisitionConfig(**settings)  # type: ignore[arg-type]


def test_a_new_device_is_disconnected_and_identified(device: DAQDevice) -> None:
    assert state_of(device) == DeviceState.DISCONNECTED
    assert device.info.serial_number
    assert device.capabilities.analog_input.channels
    with pytest.raises(InvalidStateError):
        _ = device.stream


def test_lifecycle_follows_the_state_machine(device: DAQDevice, case: DeviceCase) -> None:
    device.connect()
    assert state_of(device) == DeviceState.CONNECTED
    device.configure(make_config(device, case))
    assert state_of(device) == DeviceState.CONFIGURED
    device.start()
    assert state_of(device) == DeviceState.RUNNING
    device.stop()
    assert state_of(device) == DeviceState.CONFIGURED
    device.disconnect()
    assert state_of(device) == DeviceState.DISCONNECTED


def test_operations_outside_their_state_raise(device: DAQDevice, case: DeviceCase) -> None:
    config = make_config(device, case)
    with pytest.raises(InvalidStateError):
        device.configure(config)
    with pytest.raises(InvalidStateError):
        device.start()
    with pytest.raises(InvalidStateError):
        device.read(1, timeout_s=0.0)

    with device:
        with pytest.raises(InvalidStateError):
            device.connect()
        with pytest.raises(InvalidStateError):
            device.start()
        device.configure(config)
        with pytest.raises(InvalidStateError):
            device.read(1, timeout_s=0.0)
        device.start()
        with pytest.raises(InvalidStateError):
            device.start()
        with pytest.raises(InvalidStateError):
            device.configure(config)


def test_stop_is_harmless_when_not_running(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        device.configure(make_config(device, case))
        device.stop()
        assert state_of(device) == DeviceState.CONFIGURED
        device.start()
        device.stop()
        device.stop()
        assert state_of(device) == DeviceState.CONFIGURED


def test_validate_checks_without_changing_state(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        device.validate(make_config(device, case))
        assert state_of(device) == DeviceState.CONNECTED
        device.configure(make_config(device, case))
        device.validate(make_config(device, case))
        assert state_of(device) == DeviceState.CONFIGURED


def test_validate_rejects_unsupported_configurations(device: DAQDevice, case: DeviceCase) -> None:
    limits = device.capabilities.analog_input.ranges[0]
    with device:
        with pytest.raises(UnsupportedConfigurationError):
            device.validate(make_config(device, case, channels=(ChannelConfig(id="nope", range=limits),)))
        duplicated = (ChannelConfig(id=case.channel_ids[0], range=limits),) * 2
        with pytest.raises(UnsupportedConfigurationError):
            device.validate(make_config(device, case, channels=duplicated))
        with pytest.raises(UnsupportedConfigurationError):
            device.validate(make_config(device, case, scan_rate_hz=case.too_fast_hz))
        with pytest.raises(UnsupportedConfigurationError):
            device.validate(make_config(device, case, scan_rate_hz=1e-6))


def test_stream_describes_the_configuration(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        stream = device.configure(make_config(device, case))

        assert device.stream is stream
        assert [channel.id for channel in stream.channels] == list(case.channel_ids)
        assert [channel.column for channel in stream.channels] == list(range(len(case.channel_ids)))
        assert stream.requested_scan_rate_hz == case.scan_rate_hz
        assert stream.scan_rate_hz > 0
        assert stream.max_read_scans >= 1
        assert stream.device == device.info
        if stream.channel_skew_s is not None:
            assert len(stream.channel_skew_s) == len(stream.channels)


def test_reads_return_exact_continuous_batches(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        stream = device.configure(make_config(device, case))
        device.start()
        expected = 0
        for n_scans in (1, 7, 100, 3):
            batch = device.read(n_scans, timeout_s=1.0)
            assert batch.stream is stream
            assert batch.n_scans == n_scans
            assert batch.data.shape == (n_scans, len(case.channel_ids))
            assert batch.data.dtype == np.float64
            assert not batch.data.flags.writeable
            assert batch.first_index == expected
            expected = batch.next_index
        assert expected == 111


def test_start_resets_the_scan_index(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        device.configure(make_config(device, case))
        device.start()
        assert device.read(5, timeout_s=1.0).next_index == 5
        device.stop()
        device.start()
        assert device.read(5, timeout_s=1.0).first_index == 0


def test_reads_reject_bad_arguments(device: DAQDevice, case: DeviceCase) -> None:
    with device:
        stream = device.configure(make_config(device, case))
        device.start()
        for n_scans in (0, -1, stream.max_read_scans + 1):
            with pytest.raises(ValueError, match="n_scans"):
                device.read(n_scans, timeout_s=1.0)
        for timeout_s in (-1.0, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="timeout_s"):
                device.read(1, timeout_s=timeout_s)
        assert state_of(device) == DeviceState.RUNNING


def test_disconnect_is_allowed_from_every_state(device: DAQDevice, case: DeviceCase) -> None:
    device.disconnect()
    assert state_of(device) == DeviceState.DISCONNECTED

    device.connect()
    device.configure(make_config(device, case))
    device.start()
    device.disconnect()
    assert state_of(device) == DeviceState.DISCONNECTED
    with pytest.raises(InvalidStateError):
        _ = device.stream


def test_context_manager_connects_and_disconnects(device: DAQDevice) -> None:
    with device as connected:
        assert connected is device
        assert state_of(device) == DeviceState.CONNECTED
    assert state_of(device) == DeviceState.DISCONNECTED
