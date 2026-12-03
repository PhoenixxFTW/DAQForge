import csv
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from numpy.typing import NDArray

from daqforge import VoltageRange
from daqforge.core.errors import InvalidConfigurationError, RecordingError
from daqforge.core.models import ClockSource, DeviceInfo, InputMode, SamplingKind
from daqforge.core.sink import RunInfo, RunOutcome, RunStatus, StopReason
from daqforge.core.stream import ChannelInfo, SampleBatch, StreamInfo
from daqforge.recording import RawRecorder, Recording, export_csv, open_recording


@pytest.fixture
def run() -> RunInfo:
    names = ('Battery, "left"', "ai1")
    stream = StreamInfo(
        device=DeviceInfo(
            name="Simulator",
            vendor="DAQForge",
            model="Test",
            serial_number="csv-test",
            driver="simulated",
        ),
        channels=tuple(
            ChannelInfo(
                column=column,
                id=f"ai{column}",
                name=name,
                unit="V",
                range=VoltageRange(-10.0, 10.0),
                input_mode=InputMode.SINGLE_ENDED,
            )
            for column, name in enumerate(names)
        ),
        requested_scan_rate_hz=120.0,
        scan_rate_hz=100.0,
        sampling=SamplingKind.SIMULTANEOUS,
        channel_skew_s=None,
        clock=ClockSource.SIMULATED,
        max_read_scans=100,
    )
    return RunInfo(
        run_id="csv-run",
        stream=stream,
        anchor_wall_ns=1_800_000_000_000_000_000,
        anchor_perf_ns=10,
        start_perf_ns=(10, 20),
        clock_resolution_s=(("perf_counter", 1e-9),),
    )


def batch(run: RunInfo, data: NDArray[np.float64], first_index: int = 0) -> SampleBatch:
    return SampleBatch(
        stream=run.stream, data=data, first_index=first_index, host_received_ns=100
    )


def completed(scans: int) -> RunOutcome:
    return RunOutcome(
        status=RunStatus.COMPLETED, stop_reason=StopReason.SCAN_COUNT, scans=scans
    )


@pytest.fixture
def recording(tmp_path: Path, run: RunInfo) -> Iterator[Recording]:
    data = np.array(
        [
            [100.0, -100.0],
            [np.nextafter(1.0, 2.0), -0.0],
            [np.nextafter(0.0, 1.0), np.finfo(np.float64).max],
            [-np.pi, np.finfo(np.float64).tiny],
            [200.0, -200.0],
        ],
        dtype=np.float64,
    )
    sink = RawRecorder(tmp_path)
    sink.open(run)
    sink.write(batch(run, data))
    sink.close(completed(len(data)))
    assert sink.path is not None
    with open_recording(sink.path) as recorded:
        yield recorded


def csv_rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.reader(file))


def test_csv_range_preserves_precision_and_uses_actual_rate(
    tmp_path: Path, recording: Recording
) -> None:
    destination = tmp_path / "selected.csv"
    assert export_csv(recording, destination, start=1, stop=4) == destination

    header, *rows = csv_rows(destination)
    assert header == ["scan_index", "time_s", 'Battery, "left"_V', "ai1_V"]
    assert [row[0] for row in rows] == ["1", "2", "3"]
    assert [float(row[1]) for row in rows] == [0.01, 0.02, 0.03]
    values = np.array([row[2:] for row in rows], dtype=np.float64)
    np.testing.assert_array_equal(
        values.view(np.uint64), recording.samples()[1:4].view(np.uint64)
    )
    assert destination.read_bytes().count(b"\r\n") == 4


def test_csv_exports_only_the_committed_prefix(
    tmp_path: Path, run: RunInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr("daqforge.recording.raw.perf_counter", lambda: now)
    sink = RawRecorder(tmp_path)
    sink.open(run)
    try:
        now = 5.0
        sink.write(batch(run, np.zeros((3, 2), dtype=np.float64)))
        now = 6.0
        sink.write(batch(run, np.ones((2, 2), dtype=np.float64), first_index=3))

        assert sink.path is not None
        with open_recording(sink.path) as recording:
            assert not recording.complete
            rows = csv_rows(export_csv(recording, tmp_path / "recovered.csv"))
            assert [row[0] for row in rows[1:]] == ["0", "1", "2"]
            with pytest.raises(InvalidConfigurationError, match="3 verified scans"):
                export_csv(recording, tmp_path / "unverified.csv", stop=5)
    finally:
        sink.close(completed(5))


def test_csv_checks_ranges_and_destination(
    tmp_path: Path, recording: Recording
) -> None:
    destination = tmp_path / "samples.csv"
    for start, stop in [(-1, None), (2, 1), (0, 6)]:
        with pytest.raises(InvalidConfigurationError, match="5 verified scans"):
            export_csv(recording, destination, start=start, stop=stop)
    assert not destination.exists()

    export_csv(recording, destination, start=5)
    before = destination.read_bytes()
    assert len(csv_rows(destination)) == 1
    with pytest.raises(RecordingError, match="Could not export CSV"):
        export_csv(recording, destination)
    assert destination.read_bytes() == before


def test_csv_warns_when_rows_and_header_exceed_excel_limit(
    tmp_path: Path, recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("daqforge.recording.csv_export._EXCEL_MAX_ROWS", 5)
    with pytest.warns(UserWarning, match="Excel"):
        export_csv(recording, tmp_path / "large.csv")


def test_csv_removes_an_output_after_a_write_failure(
    tmp_path: Path, recording: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "failed.csv"
    writer = Mock()
    writer.writerow.side_effect = [None, OSError("disk full")]
    monkeypatch.setattr(csv, "writer", lambda *args, **kwargs: writer)

    with pytest.raises(RecordingError, match="disk full"):
        export_csv(recording, destination)
    assert not destination.exists()
