from collections.abc import Iterator
from dataclasses import replace
from threading import Event, get_ident
from typing import Any

import numpy as np
import pytest

from daqforge import (
    AcquisitionConfig,
    AcquisitionSession,
    ChannelConfig,
    MonitorTap,
    VoltageRange,
)
from daqforge.core.errors import (
    AcquisitionError,
    DiscontinuityError,
    InvalidConfigurationError,
    InvalidStateError,
    RecordingError,
)
from daqforge.core.events import EventKind
from daqforge.core.models import (
    AnalogInputCapabilities,
    AnalogInputChannelSpec,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    DeviceState,
    InputMode,
    SamplingKind,
)
from daqforge.core.sink import RunInfo, RunOutcome, RunStatus, StopReason
from daqforge.core.stream import SampleBatch
from daqforge.drivers.simulated import SimulatedDevice
from daqforge.recording import MemoryRecorder


@pytest.fixture
def device() -> Iterator[SimulatedDevice]:
    limits = VoltageRange(-10.0, 10.0)
    info = DeviceInfo(
        name="Simulator",
        vendor="DAQForge",
        model="Test",
        serial_number="session-test",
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
        ),
    )
    with SimulatedDevice(info, capabilities) as simulator:
        simulator.configure(
            AcquisitionConfig(
                channels=(ChannelConfig(id="ai0", range=limits),),
                scan_rate_hz=100.0,
            )
        )
        yield simulator

@pytest.mark.parametrize("max_batches", [0, -1, 1.5, True])
def test_monitor_tap_rejects_invalid_batch_limits(max_batches: object) -> None:
    with pytest.raises(
        InvalidConfigurationError,
        match="max_batches must be a positive integer",
    ):
        MonitorTap(max_batches=max_batches)  # type: ignore[arg-type]


def test_scan_limit_preserves_partial_batch_and_monitor_drops(
    device: SimulatedDevice,
) -> None:
    sink = MemoryRecorder()
    tap = MonitorTap(max_batches=1)
    metadata = {"operator": "AJ"}
    session = AcquisitionSession(
        device, [sink], stop_after_scans=23, taps=[tap], metadata=metadata
    )
    metadata["operator"] = "BK"

    result = session.run()

    assert device.state == DeviceState.CONFIGURED
    assert result.outcome == sink.outcome
    assert result.outcome.status == RunStatus.COMPLETED
    assert result.outcome.stop_reason == StopReason.SCAN_COUNT
    assert result.outcome.scans == session.progress.scans_written == 23
    assert session.progress.scans_acquired == 23
    assert session.progress.queue_depth == 0
    samples = sink.samples()
    assert not samples.flags.writeable
    np.testing.assert_array_equal(samples[:, 0], np.arange(23))
    assert sink.run_info is not None
    assert sink.run_info.metadata == {"operator": "AJ"}
    assert sink.run_info.run_id == result.run_id
    before, after = sink.run_info.start_perf_ns
    assert sink.run_info.anchor_perf_ns <= before <= after
    assert result.events == sink.events()
    assert [event.kind for event in result.events] == [
        EventKind.STARTED,
        EventKind.TAP_DROPS,
        EventKind.STOPPED,
    ]
    assert result.tap_drops == tap.dropped_batches == 2
    assert [batch.first_index for batch in tap.drain()] == [20]
    assert tap.drain() == []


@pytest.mark.parametrize(("duration_s", "scans"), [(0.07, 7), (0.071, 8)])
def test_duration_uses_actual_rate_and_stream_read_limits(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
    duration_s: float,
    scans: int,
) -> None:
    monkeypatch.setattr(
        device,
        "_stream_info",
        replace(
            device.stream,
            requested_scan_rate_hz=90.0,
            max_read_scans=3,
            min_latency_s=4.0,
        ),
    )
    read = device.read
    requests = []

    def record_read(n_scans: int, timeout_s: float) -> SampleBatch:
        requests.append((n_scans, timeout_s))
        return read(n_scans, timeout_s)

    monkeypatch.setattr(device, "read", record_read)
    result = AcquisitionSession(device, [], stop_after_s=duration_s).run()

    assert result.outcome.scans == scans
    assert requests == [(3, 4.0), (3, 4.0), (scans - 6, 4.0)]


def test_stop_finishes_active_read_on_the_device_thread(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = Event()
    release = Event()
    device_threads = []
    start, read, stop = device.start, device.read, device.stop

    def record_start() -> None:
        device_threads.append(get_ident())
        start()

    def block_read(n_scans: int, timeout_s: float) -> SampleBatch:
        device_threads.append(get_ident())
        reading.set()
        assert release.wait(5)
        return read(n_scans, timeout_s)

    def record_stop() -> None:
        device_threads.append(get_ident())
        stop()

    monkeypatch.setattr(device, "start", record_start)
    monkeypatch.setattr(device, "read", block_read)
    monkeypatch.setattr(device, "stop", record_stop)
    sink = MemoryRecorder()
    session = AcquisitionSession(device, [sink])
    with session:
        try:
            assert reading.wait(5)
            assert session.wait(0) is None
            session.request_stop()
            session.request_stop()
        finally:
            release.set()

    result = session.wait()
    assert result is not None
    assert result.outcome.stop_reason == StopReason.REQUESTED
    assert result.outcome.scans == 10
    (requested,) = [
        event for event in sink.events() if event.kind == EventKind.STOP_REQUESTED
    ]
    assert requested.scan_index == 0
    assert len(device_threads) == 3
    assert len(set(device_threads)) == 1
    assert device_threads[0] != get_ident()
    assert device.state == DeviceState.CONFIGURED


@pytest.mark.parametrize("offset", [-1, 1])
def test_discontinuity_drains_valid_batches(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
    offset: int,
) -> None:
    read = device.read

    def corrupt_read(n_scans: int, timeout_s: float) -> SampleBatch:
        batch = read(n_scans, timeout_s)
        return (
            replace(batch, first_index=batch.first_index + offset)
            if batch.first_index
            else batch
        )

    monkeypatch.setattr(device, "read", corrupt_read)
    sink = MemoryRecorder()
    session = AcquisitionSession(device, [sink], stop_after_scans=30)
    with pytest.raises(DiscontinuityError, match="Expected scan index 10"):
        session.run()

    assert sink.outcome is not None
    assert sink.outcome.status == RunStatus.FAILED
    assert sink.outcome.scans == 10
    np.testing.assert_array_equal(sink.samples()[:, 0], np.arange(10))
    (event,) = [
        event for event in sink.events() if event.kind == EventKind.DISCONTINUITY
    ]
    assert event.details["actual_index"] == 10 + offset
    assert device.state == DeviceState.CONFIGURED


def test_writer_failure_releases_a_full_queue(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = Event()
    release = Event()
    sink = MemoryRecorder()

    class SignalPendingBatch(MonitorTap):
        def _offer(self, batch: SampleBatch) -> bool:
            if batch.first_index == 2:
                pending.set()
            return super()._offer(batch)

    def fail_write(batch: SampleBatch) -> None:
        assert release.wait(5)
        raise OSError("disk full")

    monkeypatch.setattr(sink, "write", fail_write)
    session = AcquisitionSession(
        device,
        [sink],
        batch_s=0.01,
        queue_s=0.01,
        taps=[SignalPendingBatch()],
    )
    session.start()
    try:
        assert pending.wait(5)
        assert session.progress.queue_depth == 1
    finally:
        release.set()

    with pytest.raises(RecordingError, match="disk full"):
        session.wait(5)
    assert device.state == DeviceState.CONFIGURED
    assert sink.outcome is not None
    assert sink.outcome.status == RunStatus.FAILED
    assert sink.outcome.scans == 0
    assert EventKind.SINK_ERROR in {event.kind for event in sink.events()}


def test_cleanup_preserves_first_error_and_closes_other_sinks(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = device.stop
    first, second = MemoryRecorder(), MemoryRecorder()

    def fail_stop() -> None:
        stop()
        raise OSError("device stop failed")

    def fail_close(outcome: RunOutcome) -> None:
        raise OSError("sink close failed")

    monkeypatch.setattr(device, "stop", fail_stop)
    monkeypatch.setattr(first, "close", fail_close)
    session = AcquisitionSession(device, [first, second], stop_after_scans=1)

    with pytest.raises(AcquisitionError, match="device stop failed") as error:
        session.run()
    assert any("sink close failed" in note for note in error.value.__notes__)
    assert second.outcome is not None
    assert second.outcome.status == RunStatus.FAILED
    assert second.outcome.scans == 1
    assert EventKind.SINK_ERROR in {event.kind for event in second.events()}


def test_stalled_device_stop_still_closes_the_sink(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = Event()
    stopped = Event()
    stop = device.stop

    def block_stop() -> None:
        try:
            assert release.wait(5)
        finally:
            stop()
            stopped.set()

    monkeypatch.setattr(device, "stop", block_stop)
    sink = MemoryRecorder()
    session = AcquisitionSession(
        device, [sink], stop_after_scans=1, shutdown_timeout_s=0.5
    )
    session.start()
    try:
        with pytest.raises(AcquisitionError, match="shutdown deadline"):
            session.wait(5)
        assert sink.outcome is not None
        assert sink.outcome.status == RunStatus.FAILED
        assert sink.outcome.scans == 1
    finally:
        release.set()
        assert stopped.wait(5)


def test_sink_open_failure_closes_opened_sinks(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, broken, last = MemoryRecorder(), MemoryRecorder(), MemoryRecorder()

    def fail_open(run: RunInfo) -> None:
        raise OSError("can't open recording")

    monkeypatch.setattr(broken, "open", fail_open)
    session = AcquisitionSession(device, [first, broken, last], stop_after_scans=2)

    with pytest.raises(RecordingError, match="can't open recording"):
        session.run()
    assert device.state == DeviceState.CONFIGURED
    assert first.outcome is not None
    assert first.outcome.status == RunStatus.FAILED
    assert first.samples().shape == (0, 1)
    assert EventKind.SINK_ERROR in {event.kind for event in first.events()}
    assert last.run_info is None


def test_stalled_writer_keeps_exclusive_ownership_until_cleanup(
    device: SimulatedDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writing, release, closed = Event(), Event(), Event()
    sink = MemoryRecorder()
    write, close = sink.write, sink.close
    writer_threads = []

    def block_write(batch: SampleBatch) -> None:
        writer_threads.append(get_ident())
        writing.set()
        assert release.wait(5)
        write(batch)

    def record_close(outcome: RunOutcome) -> None:
        writer_threads.append(get_ident())
        close(outcome)
        closed.set()

    monkeypatch.setattr(sink, "write", block_write)
    monkeypatch.setattr(sink, "close", record_close)
    session = AcquisitionSession(
        device, [sink], stop_after_scans=1, shutdown_timeout_s=0.5
    )
    session.start()
    try:
        assert writing.wait(5)
        with pytest.raises(RecordingError, match="writer stalled"):
            session.wait(5)
        assert sink.outcome is None
    finally:
        release.set()
        assert closed.wait(5)

    assert device.state == DeviceState.CONFIGURED
    assert sink.outcome is not None
    assert sink.outcome.status == RunStatus.FAILED
    assert writer_threads[0] == writer_threads[1] != get_ident()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"stop_after_scans": 10, "stop_after_s": 1.0}, "Choose either"),
        ({"stop_after_scans": 0}, "stop_after_scans must be a positive integer"),
        ({"stop_after_scans": True}, "stop_after_scans must be a positive integer"),
        ({"stop_after_s": 0.0}, "stop_after_s must be finite and positive"),
        ({"batch_s": float("inf")}, "batch_s must be finite and positive"),
        ({"read_timeout_s": -1.0}, "read_timeout_s must be finite and nonnegative"),
    ],
)
def test_invalid_session_options_are_rejected(
    device: SimulatedDevice,
    kwargs: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(InvalidConfigurationError, match=message):
        AcquisitionSession(device, [], **kwargs)


def test_session_cannot_wait_or_start_twice(device: SimulatedDevice) -> None:
    session = AcquisitionSession(device, [], stop_after_scans=1)

    with pytest.raises(InvalidStateError, match="Start the acquisition session"):
        session.wait()

    session.start()
    with pytest.raises(InvalidStateError, match="only be started once"):
        session.start()

    assert session.wait(5) is not None
    session.request_stop()


def test_progress_without_sinks_counts_acquired_scans(
    device: SimulatedDevice,
) -> None:
    result = AcquisitionSession(device, [], stop_after_scans=7).run()

    assert result.outcome.status == RunStatus.COMPLETED
    assert result.outcome.scans == 7
