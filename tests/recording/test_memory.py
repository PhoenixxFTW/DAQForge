from collections.abc import Iterator

import numpy as np
import pytest

from daqforge import AcquisitionConfig, ChannelConfig, VoltageRange
from daqforge.core.errors import InvalidConfigurationError, RecordingError
from daqforge.core.events import EventKind, IntegrityEvent
from daqforge.core.models import (
    AnalogInputCapabilities,
    AnalogInputChannelSpec,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    InputMode,
    SamplingKind,
)
from daqforge.core.sink import RunInfo, RunOutcome, RunStatus, StopReason
from daqforge.core.stream import SampleBatch
from daqforge.drivers.simulated import SimulatedDevice
from daqforge.recording import MemoryRecorder


@pytest.fixture
def run() -> Iterator[RunInfo]:
    limits = VoltageRange(-10.0, 10.0)
    info = DeviceInfo(
        name="Simulator",
        vendor="DAQForge",
        model="Test",
        serial_number="memory-test",
        driver="simulated",
    )
    capabilities = DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=(
                AnalogInputChannelSpec(
                    id="ai0",
                    input_modes=frozenset({InputMode.SINGLE_ENDED}),
                ),
            ),
            ranges=(limits,),
            resolution_bits=16,
            sampling=SamplingKind.SIMULTANEOUS,
            min_scan_rate_hz=1.0,
            max_scan_rate_hz=1000.0,
            max_aggregate_rate_hz=None,
            clock_sources=frozenset({ClockSource.INTERNAL}),
        )
    )
    with SimulatedDevice(info, capabilities) as device:
        stream = device.configure(
            AcquisitionConfig(
                channels=(ChannelConfig(id="ai0", range=limits),),
                scan_rate_hz=100.0,
            )
        )
        yield RunInfo(
            run_id="memory-run",
            stream=stream,
            anchor_wall_ns=100,
            anchor_perf_ns=10,
            start_perf_ns=(10, 20),
            clock_resolution_s=(("perf_counter", 1e-9),),
        )


def batch(run: RunInfo, first: int, count: int) -> SampleBatch:
    data = np.arange(first, first + count, dtype=np.float64).reshape(count, 1)
    return SampleBatch(
        stream=run.stream,
        data=data,
        first_index=first,
        host_received_ns=100 + first,
    )


def outcome(scans: int, status: RunStatus = RunStatus.COMPLETED) -> RunOutcome:
    return RunOutcome(
        status=status,
        stop_reason=StopReason.SCAN_COUNT
        if status == RunStatus.COMPLETED
        else StopReason.ERROR,
        scans=scans,
    )


@pytest.mark.parametrize("max_scans", [-1, 1.5, True])
def test_memory_recorder_rejects_invalid_limits(max_scans: object) -> None:
    with pytest.raises(InvalidConfigurationError, match="max_scans"):
        MemoryRecorder(max_scans=max_scans)  # type: ignore[arg-type]


def test_memory_recorder_collects_batches_events_and_outcome(run: RunInfo) -> None:
    metadata = {"operator": "AJ"}
    run = RunInfo(
        run_id=run.run_id,
        stream=run.stream,
        anchor_wall_ns=run.anchor_wall_ns,
        anchor_perf_ns=run.anchor_perf_ns,
        start_perf_ns=run.start_perf_ns,
        clock_resolution_s=run.clock_resolution_s,
        metadata=metadata,
    )
    metadata["operator"] = "BK"
    recorder = MemoryRecorder()

    recorder.open(run)
    recorder.write(batch(run, 0, 3))
    recorder.write(batch(run, 3, 2))
    recorder.write_event(
        IntegrityEvent(
            kind=EventKind.DEVICE_ERROR,
            scan_index=5,
            host_perf_ns=50,
            message="test event",
        )
    )
    recorder.close(outcome(5))

    np.testing.assert_array_equal(recorder.samples()[:, 0], np.arange(5))
    assert not recorder.samples().flags.writeable
    assert recorder.run_info is not None
    assert recorder.run_info.metadata == {"operator": "AJ"}
    assert recorder.outcome == outcome(5)
    assert [event.kind for event in recorder.events()] == [EventKind.DEVICE_ERROR]


def test_memory_recorder_enforces_maximum_scan_count(run: RunInfo) -> None:
    recorder = MemoryRecorder(max_scans=4)
    recorder.open(run)
    recorder.write(batch(run, 0, 3))

    with pytest.raises(RecordingError, match="exceed the 4-scan limit"):
        recorder.write(batch(run, 3, 2))

    recorder.close(outcome(3))
    assert recorder.samples().shape == (3, 1)


def test_memory_recorder_requires_open_and_rejects_duplicate_close(
    run: RunInfo,
) -> None:
    recorder = MemoryRecorder()

    with pytest.raises(RecordingError, match="has no run"):
        recorder.samples()
    with pytest.raises(RecordingError, match="closed"):
        recorder.write(batch(run, 0, 1))

    recorder.open(run)
    recorder.close(outcome(0))

    with pytest.raises(RecordingError, match="closed"):
        recorder.write(batch(run, 0, 1))
    with pytest.raises(RecordingError, match="closed"):
        recorder.close(outcome(0))


def test_memory_recorder_can_open_again_after_close(run: RunInfo) -> None:
    recorder = MemoryRecorder()

    recorder.open(run)
    recorder.write(batch(run, 0, 2))
    recorder.close(outcome(2))
    recorder.open(run)

    assert recorder.samples().shape == (0, 1)
    assert recorder.outcome is None
    assert recorder.events() == ()
