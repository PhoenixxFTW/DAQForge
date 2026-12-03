import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from daqforge import AcquisitionConfig, AcquisitionSession, ChannelConfig, VoltageRange
from daqforge.core.errors import RecordingError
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
from daqforge.drivers.simulated import Counter, SimulatedDevice
from daqforge.recording import RawRecorder, open_recording


@pytest.fixture
def device() -> Iterator[SimulatedDevice]:
    channel_ids = ("ai0", "ai1")
    limits = VoltageRange(-10.0, 10.0)
    info = DeviceInfo(
        name="Simulator",
        vendor="DAQForge",
        model="Test",
        serial_number="raw-test",
        driver="simulated",
        software=(("simulator", "test"),),
    )
    capabilities = DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=tuple(
                AnalogInputChannelSpec(
                    id=channel_id, input_modes=frozenset({InputMode.SINGLE_ENDED})
                )
                for channel_id in channel_ids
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
    with SimulatedDevice(
        info, capabilities, signals={"ai1": Counter(-0.25)}
    ) as simulator:
        simulator.configure(
            AcquisitionConfig(
                channels=tuple(
                    ChannelConfig(id=channel_id, range=limits)
                    for channel_id in channel_ids
                ),
                scan_rate_hz=100.0,
            )
        )
        yield simulator


@pytest.fixture
def run(device: SimulatedDevice) -> RunInfo:
    return RunInfo(
        run_id="test-run",
        stream=device.stream,
        anchor_wall_ns=1_800_000_000_000_000_000,
        anchor_perf_ns=10,
        start_perf_ns=(10, 20),
        clock_resolution_s=(("perf_counter", 1e-9),),
    )


def batch(run: RunInfo, first: int, count: int) -> SampleBatch:
    data = np.arange(first * 2, (first + count) * 2, dtype=np.float64).reshape(count, 2)
    return SampleBatch(
        stream=run.stream, data=data, first_index=first, host_received_ns=100 + first
    )


def completed(scans: int) -> RunOutcome:
    return RunOutcome(
        status=RunStatus.COMPLETED, stop_reason=StopReason.SCAN_COUNT, scans=scans
    )


def test_session_records_and_reopens_exact_samples(
    tmp_path: Path, device: SimulatedDevice
) -> None:
    sink = RawRecorder(tmp_path / "runs", label="battery check")
    result = AcquisitionSession(
        device, [sink], stop_after_scans=23, metadata={"operator": "AJ"}
    ).run()

    path = sink.path
    assert path is not None
    assert path.name.endswith("_battery_check")
    with open_recording(path) as recording:
        assert recording.complete
        assert recording.info.outcome == result.outcome
        assert recording.info.run.run_id == result.run_id
        assert recording.info.run.stream == device.stream
        assert recording.info.run.metadata == {"operator": "AJ"}
        assert recording.n_scans == 23
        assert recording.unverified_bytes == 0
        assert isinstance(recording.samples(), np.memmap)
        assert not recording.samples().flags.writeable
        indices = np.arange(23, dtype=np.float64)
        expected = np.column_stack((indices, indices * -0.25))
        np.testing.assert_array_equal(recording.samples(), expected)
        assert (path / "samples.f64").read_bytes() == expected.astype("<f8").tobytes()
        assert recording.events()[:-1] == result.events
        assert recording.events()[-1].kind == EventKind.COMMIT
        assert recording.events()[-1].details == {"scans_committed": 23}

    with pytest.raises(RecordingError, match="closed"):
        recording.samples()
    timing = (path / "host_timing.csv").read_text(encoding="utf-8").splitlines()
    assert timing[0] == "first_index,n_scans,host_received_ns"
    assert [row.split(",")[:2] for row in timing[1:]] == [
        ["0", "10"],
        ["10", "10"],
        ["20", "3"],
    ]


def test_in_progress_run_exposes_the_last_commit(
    tmp_path: Path, run: RunInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0

    def clock() -> float:
        return now

    monkeypatch.setattr("daqforge.recording.raw.perf_counter", clock)
    sink = RawRecorder(tmp_path, fsync_interval_s=5.0)
    sink.open(run)
    try:
        now = 5.0
        sink.write(batch(run, 0, 3))
        now = 6.0
        sink.write(batch(run, 3, 2))

        assert sink.path is not None
        with open_recording(sink.path) as recording:
            assert not recording.complete
            assert recording.info.status == RunStatus.IN_PROGRESS
            assert recording.n_scans == 3
            assert recording.unverified_bytes == 2 * 2 * 8
            np.testing.assert_array_equal(recording.samples(), batch(run, 0, 3).data)
    finally:
        sink.close(completed(5))


def test_reader_uses_whole_rows_and_ignores_torn_events(
    tmp_path: Path, run: RunInfo
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.write(batch(run, 0, 5))
    sink.close(completed(5))
    assert sink.path is not None

    samples_path = sink.path / "samples.f64"
    row_bytes = 2 * 8
    with samples_path.open("r+b") as file:
        file.truncate(3 * row_bytes + 7)
    with (sink.path / "events.jsonl").open("ab") as file:
        file.write(b'{"kind": "commit", "details":')

    with open_recording(sink.path) as recording:
        assert not recording.complete
        assert recording.n_scans == 3
        assert recording.unverified_bytes == 7
        assert len(recording.events()) == 1
        np.testing.assert_array_equal(recording.samples(), batch(run, 0, 3).data)


def test_empty_recording_and_existing_directory(tmp_path: Path, run: RunInfo) -> None:
    sink = RawRecorder(tmp_path, label="../battery:test")
    sink.open(run)
    sink.close(completed(0))
    assert sink.path is not None
    assert sink.path.parent == tmp_path
    assert sink.path.name.endswith("_battery_test")

    second = RawRecorder(tmp_path, label="../battery:test")
    with pytest.raises(RecordingError, match="Could not open recording"):
        second.open(run)

    with open_recording(sink.path) as recording:
        assert recording.complete
        assert recording.samples().shape == (0, 2)
        assert not recording.samples().flags.writeable


def test_timing_write_failure_leaves_only_the_valid_prefix(
    tmp_path: Path, run: RunInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RawRecorder(tmp_path, fsync_interval_s=0)
    sink.open(run)
    sink.write(batch(run, 0, 3))

    def disk_full(row: str) -> int:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(sink._timing, "write", disk_full)
        with pytest.raises(RecordingError, match="disk full"):
            sink.write(batch(run, 3, 2))
    sink.close(
        RunOutcome(
            status=RunStatus.FAILED,
            stop_reason=StopReason.ERROR,
            scans=3,
            error="disk full",
        )
    )

    assert sink.path is not None
    with open_recording(sink.path) as recording:
        assert recording.info.status == RunStatus.FAILED
        assert not recording.complete
        assert recording.n_scans == 3
        assert recording.unverified_bytes == 2 * 2 * 8
        np.testing.assert_array_equal(recording.samples(), batch(run, 0, 3).data)


def test_failed_metadata_replace_leaves_a_readable_recording(
    tmp_path: Path, run: RunInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.write(batch(run, 0, 3))
    attempts = 0

    def locked(path: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        raise PermissionError("metadata is locked")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", locked)
        patch.setattr("daqforge.recording.raw.sleep", lambda _: None)
        with pytest.raises(RecordingError, match="metadata is locked"):
            sink.close(completed(3))

    assert attempts == 10
    assert sink.path is not None
    with open_recording(sink.path) as recording:
        assert recording.info.status == RunStatus.IN_PROGRESS
        assert not recording.complete
        assert recording.n_scans == 3
        assert recording.unverified_bytes == 0


def test_raw_recorder_rejects_duplicate_open_and_wrong_batches(
    tmp_path: Path, run: RunInfo
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    assert sink.path is not None

    with pytest.raises(RecordingError, match="already open"):
        sink.open(run)
    with pytest.raises(RecordingError, match="expects a batch starting at scan 0"):
        sink.write(batch(run, 1, 1))

    wrong_stream = replace(run.stream, device=replace(run.stream.device, name="other"))
    wrong_batch = replace(batch(run, 0, 1), stream=wrong_stream)
    with pytest.raises(RecordingError, match="different stream"):
        sink.write(wrong_batch)

    sink.close(completed(0))


def test_raw_recorder_rejects_commit_events_and_completed_scan_mismatch(
    tmp_path: Path, run: RunInfo
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.write(batch(run, 0, 2))

    commit = IntegrityEvent(
        kind=EventKind.COMMIT,
        scan_index=2,
        host_perf_ns=10,
        message="test",
        details={"scans_committed": 2},
    )
    with pytest.raises(RecordingError, match="writes its own commit"):
        sink.write_event(commit)

    with pytest.raises(RecordingError, match="does not match the recorded scans"):
        sink.close(completed(1))
    assert sink.path is not None

    with open_recording(sink.path) as recording:
        assert recording.info.status == RunStatus.IN_PROGRESS
        assert recording.n_scans == 0
        assert recording.unverified_bytes == 2 * 2 * 8


def test_raw_recorder_operations_after_close_are_rejected(
    tmp_path: Path, run: RunInfo
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.close(completed(0))

    with pytest.raises(RecordingError, match="closed"):
        sink.write(batch(run, 0, 1))
    with pytest.raises(RecordingError, match="closed"):
        sink.close(completed(0))


def test_reader_rejects_unsupported_format_version(
    tmp_path: Path, run: RunInfo
) -> None:
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.close(completed(0))
    assert sink.path is not None

    metadata_path = sink.path / "recording.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["format_version"] = 999
    metadata_path.write_text(
        json.dumps(metadata),
        encoding="utf-8",
    )

    with pytest.raises(RecordingError, match="Unsupported recording format version"):
        open_recording(sink.path)
