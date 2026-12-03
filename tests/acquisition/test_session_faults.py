"""Fault injection: every way the simulator can lose data must surface as an error (C3)."""

from collections.abc import Sequence

import numpy as np
import pytest

from daqforge import AcquisitionSession
from daqforge.core.errors import (
    AcquisitionTimeoutError,
    DAQError,
    DeviceDisconnectedError,
    DiscontinuityError,
    InvalidStateError,
    OverrunError,
)
from daqforge.core.events import EventKind
from daqforge.core.models import AcquisitionConfig, ChannelConfig, DeviceState
from daqforge.core.sink import RunStatus
from daqforge.drivers.simulated import (
    USB1808X_ADVERTISED,
    DisconnectAt,
    Fault,
    GapAt,
    OverrunAt,
    SimulatedDevice,
    StallAt,
)
from daqforge.recording import MemoryRecorder


def state_of(device: SimulatedDevice) -> DeviceState:
    # A call keeps mypy from reusing the state narrowed by earlier asserts.
    return device.state


def running_device(faults: Sequence[Fault]) -> SimulatedDevice:
    device = SimulatedDevice.from_profile(USB1808X_ADVERTISED, faults=faults)
    device.connect()
    device.configure(
        AcquisitionConfig(
            channels=(ChannelConfig(id="ai0", range=device.capabilities.analog_input.ranges[0]),),
            scan_rate_hz=100.0,
        )
    )
    return device


@pytest.mark.parametrize(
    ("fault", "error"),
    [(OverrunAt(20), OverrunError), (DisconnectAt(20), DeviceDisconnectedError)],
)
def test_fatal_faults_raise_and_fault_the_device(fault: Fault, error: type[DAQError]) -> None:
    device = running_device([fault])
    device.start()

    assert device.read(10, timeout_s=1.0).next_index == 10
    assert device.read(10, timeout_s=1.0).next_index == 20
    with pytest.raises(error):
        device.read(10, timeout_s=1.0)
    assert device.state == DeviceState.FAULTED
    with pytest.raises(InvalidStateError):
        device.read(10, timeout_s=1.0)
    device.disconnect()
    assert state_of(device) == DeviceState.DISCONNECTED


def test_a_fault_triggers_on_the_read_that_crosses_its_index() -> None:
    device = running_device([OverrunAt(15)])
    device.start()

    assert device.read(10, timeout_s=1.0).next_index == 10
    with pytest.raises(OverrunError):
        device.read(10, timeout_s=1.0)


def test_a_stall_uses_up_read_timeouts_without_losing_scans() -> None:
    device = running_device([StallAt(10, seconds=0.25)])
    device.start()
    device.read(10, timeout_s=0.1)

    for _ in range(2):
        with pytest.raises(AcquisitionTimeoutError):
            device.read(10, timeout_s=0.1)
        assert device.state == DeviceState.RUNNING
    batch = device.read(10, timeout_s=0.1)

    assert batch.first_index == 10
    np.testing.assert_array_equal(batch.data[:, 0], np.arange(10, 20))


def test_a_gap_skips_scans_silently() -> None:
    device = running_device([GapAt(10, n_scans=5)])
    device.start()

    assert device.read(10, timeout_s=1.0).next_index == 10
    batch = device.read(10, timeout_s=1.0)

    assert batch.first_index == 15
    assert device.state == DeviceState.RUNNING


def test_faults_trigger_again_after_a_restart() -> None:
    device = running_device([GapAt(0, n_scans=3)])

    for _ in range(2):
        device.start()
        assert device.read(5, timeout_s=1.0).first_index == 3
        device.stop()


@pytest.mark.parametrize(
    ("fault", "error", "event", "read_timeout_s"),
    [
        (OverrunAt(50), OverrunError, EventKind.OVERRUN, None),
        (DisconnectAt(50), DeviceDisconnectedError, EventKind.DISCONNECTED, None),
        (GapAt(50, n_scans=7), DiscontinuityError, EventKind.DISCONTINUITY, None),
        (StallAt(50, seconds=5.0), AcquisitionTimeoutError, EventKind.TIMEOUT, 0.5),
    ],
)
def test_session_fails_the_run_and_records_the_event(
    fault: Fault, error: type[DAQError], event: EventKind, read_timeout_s: float | None
) -> None:
    device = running_device([fault])
    sink = MemoryRecorder()
    session = AcquisitionSession(device, [sink], stop_after_scans=200, read_timeout_s=read_timeout_s)

    with pytest.raises(error):
        session.run()

    assert sink.outcome is not None
    assert sink.outcome.status == RunStatus.FAILED
    assert sink.outcome.scans == 50
    assert [recorded.kind for recorded in sink.events() if recorded.kind == event] == [event]
    np.testing.assert_array_equal(sink.samples()[:, 0], np.arange(50))
    assert device.state in {DeviceState.FAULTED, DeviceState.CONFIGURED}
