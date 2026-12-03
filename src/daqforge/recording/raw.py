"""DAQForge raw recordings with little-endian samples and a commit log."""

import json
import os
import re
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from time import perf_counter, perf_counter_ns, sleep
from typing import Any, BinaryIO, Self, TextIO

import numpy as np
from numpy.typing import NDArray

from daqforge.core.errors import InvalidConfigurationError, RecordingError
from daqforge.core.events import EventKind, IntegrityEvent
from daqforge.core.models import (
    ClockSource,
    DeviceInfo,
    InputMode,
    SamplingKind,
    VoltageRange,
)
from daqforge.core.sink import RunInfo, RunOutcome, RunStatus, StopReason
from daqforge.core.stream import ChannelInfo, SampleBatch, StreamInfo

__all__ = ["RawRecorder", "Recording", "RecordingInfo", "open_recording"]

_FORMAT_VERSION = 1
_SAMPLE_DTYPE = np.dtype("<f8")
_SAMPLES_FILE = "samples.f64"
_TIMING_FILE = "host_timing.csv"
_EVENTS_FILE = "events.jsonl"
_METADATA_FILE = "recording.json"


class RawRecorder:
    """Record scans in a new directory for each run.

    The path is available after open(). A zero fsync interval commits every
    batch. All sink methods are called by the session's writer.
    """

    def __init__(
        self, output_dir: Path, *, label: str = "", fsync_interval_s: float = 5.0
    ) -> None:
        if not isfinite(fsync_interval_s) or fsync_interval_s < 0:
            raise InvalidConfigurationError(
                "fsync_interval_s must be finite and nonnegative."
            )
        self._output_dir = Path(output_dir)
        self._label = (
            re.sub(r"[^a-zA-Z0-9_.-]+", "_", label).strip("._-")[:64].rstrip(".")
        )
        self._fsync_interval_s = fsync_interval_s
        self._path: Path | None = None
        self._files: ExitStack | None = None
        self._samples: BinaryIO
        self._timing: TextIO
        self._events: TextIO
        self._run: RunInfo
        self._n_scans = 0
        self._last_sync = 0.0
        self._write_failed = False
        self._event_failed = False

    @property
    def path(self) -> Path | None:
        """Directory of the most recently opened run."""
        return self._path

    def open(self, run: RunInfo) -> None:
        if self._files is not None:
            raise RecordingError("The raw recorder is already open.")
        if not run.stream.channels:
            raise RecordingError("A recording needs at least one channel.")

        timestamp = datetime.fromtimestamp(run.anchor_wall_ns // 1_000_000_000, UTC)
        name = timestamp.strftime("%Y%m%dT%H%M%SZ")
        if self._label:
            name = f"{name}_{self._label}"
        path = (self._output_dir / name).absolute()

        try:
            path.mkdir(parents=True, exist_ok=False)
            with ExitStack() as files:
                samples = files.enter_context((path / _SAMPLES_FILE).open("xb"))
                timing = files.enter_context(
                    (path / _TIMING_FILE).open("x", encoding="utf-8", newline="\n")
                )
                events = files.enter_context(
                    (path / _EVENTS_FILE).open("x", encoding="utf-8", newline="\n")
                )
                timing.write("first_index,n_scans,host_received_ns\n")
                timing.flush()
                _write_metadata(path, run)
                _sync_directory(path.parent)
                self._files = files.pop_all()
        except (OSError, ValueError, TypeError) as exc:
            raise RecordingError(f"Could not open recording {path}: {exc}") from exc

        self._path = path
        self._run = run
        self._samples = samples
        self._timing = timing
        self._events = events
        self._n_scans = 0
        self._last_sync = perf_counter()
        self._write_failed = False
        self._event_failed = False

    def write(self, batch: SampleBatch) -> None:
        if self._files is None:
            raise RecordingError("The raw recorder is closed.")
        if self._write_failed or self._event_failed:
            raise RecordingError("The raw recorder has a write failure.")
        if batch.stream is not self._run.stream and batch.stream != self._run.stream:
            raise RecordingError("The batch belongs to a different stream.")
        if batch.first_index != self._n_scans or batch.n_scans == 0:
            raise RecordingError(
                f"The recording expects a batch starting at scan {self._n_scans}."
            )

        try:
            data = memoryview(batch.data.astype(_SAMPLE_DTYPE, copy=False)).cast("B")
            if self._samples.write(data) != data.nbytes:
                raise OSError("Short write to the sample file.")
            self._samples.flush()
            self._timing.write(
                f"{batch.first_index},{batch.n_scans},{batch.host_received_ns}\n"
            )
            self._timing.flush()
            self._n_scans = batch.next_index
            if perf_counter() - self._last_sync >= self._fsync_interval_s:
                self._commit()
        except OSError as exc:
            self._write_failed = True
            raise RecordingError(
                f"Could not write samples to {self._path}: {exc}"
            ) from exc

    def write_event(self, event: IntegrityEvent) -> None:
        if self._files is None:
            raise RecordingError("The raw recorder is closed.")
        if event.kind == EventKind.COMMIT:
            raise RecordingError("The raw recorder writes its own commit events.")
        try:
            self._append_event(event)
        except (OSError, ValueError, TypeError) as exc:
            raise RecordingError(
                f"Could not write an event to {self._path}: {exc}"
            ) from exc

    def close(self, outcome: RunOutcome) -> None:
        if self._files is None:
            raise RecordingError("The raw recorder is closed.")
        assert self._path is not None
        try:
            with self._files:
                if outcome.status == RunStatus.COMPLETED and (
                    self._write_failed or outcome.scans != self._n_scans
                ):
                    raise RecordingError(
                        "The completed outcome does not match the recorded scans."
                    )
                self._commit()
            _write_metadata(
                self._path,
                self._run,
                RunOutcome(
                    status=outcome.status,
                    stop_reason=outcome.stop_reason,
                    scans=self._n_scans,
                    error=outcome.error,
                ),
            )
        except (OSError, ValueError, TypeError) as exc:
            raise RecordingError(
                f"Could not finalize recording {self._path}: {exc}"
            ) from exc
        finally:
            self._files = None

    def _append_event(self, event: IntegrityEvent) -> None:
        if self._event_failed:
            raise OSError("An earlier write to the event log failed.")
        line = json.dumps(
            {
                "kind": event.kind,
                "scan_index": event.scan_index,
                "host_perf_ns": event.host_perf_ns,
                "message": event.message,
                "details": dict(event.details),
            },
            allow_nan=False,
        )
        try:
            self._events.write(line + "\n")
            self._events.flush()
        except OSError:
            self._event_failed = True
            raise

    def _commit(self) -> None:
        # The journal can only advertise scans after their samples and timing are synced.
        self._samples.flush()
        self._timing.flush()
        os.fsync(self._samples.fileno())
        os.fsync(self._timing.fileno())
        self._append_event(
            IntegrityEvent(
                kind=EventKind.COMMIT,
                scan_index=self._n_scans,
                host_perf_ns=perf_counter_ns(),
                message="Synced recording to disk.",
                details={"scans_committed": self._n_scans},
            )
        )
        os.fsync(self._events.fileno())
        self._last_sync = perf_counter()


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordingInfo:
    format_version: int
    run: RunInfo
    outcome: RunOutcome | None

    @property
    def status(self) -> RunStatus:
        return RunStatus.IN_PROGRESS if self.outcome is None else self.outcome.status


class Recording:
    """A read-only snapshot of a recording's verified scans.

    A complete recording has a successful outcome and a matching commit.
    Closing it releases the reader's reference to the samples. Arrays or views
    retained by the caller keep their mapping alive until they are released.
    """

    def __init__(
        self,
        path: Path,
        info: RecordingInfo,
        samples: NDArray[np.float64],
        events: tuple[IntegrityEvent, ...],
        *,
        complete: bool,
        unverified_bytes: int,
    ) -> None:
        self.path = path
        self.info = info
        self.complete = complete
        self.n_scans = int(samples.shape[0])
        self.unverified_bytes = unverified_bytes
        self._samples: NDArray[np.float64] | None = samples
        self._events = events

    def samples(self) -> NDArray[np.float64]:
        if self._samples is None:
            raise RecordingError("The recording reader is closed.")
        return self._samples

    def events(self) -> tuple[IntegrityEvent, ...]:
        return self._events

    def close(self) -> None:
        self._samples = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def open_recording(path: Path | str) -> Recording:
    """Read a raw recording up to the last complete row confirmed by its journal."""
    path = Path(path)
    try:
        with (path / _METADATA_FILE).open(encoding="utf-8") as file:
            info = _read_metadata(json.load(file))
        events, committed, journal_complete = _read_events(path / _EVENTS_FILE)

        n_channels = len(info.run.stream.channels)
        row_bytes = n_channels * _SAMPLE_DTYPE.itemsize
        with (path / _SAMPLES_FILE).open("rb") as file:
            n_bytes = os.fstat(file.fileno()).st_size
            n_scans = min(n_bytes // row_bytes, committed or 0)
            shape = (n_scans, n_channels)
            samples = (
                np.memmap(file, dtype=_SAMPLE_DTYPE, mode="r", shape=shape)
                if n_scans
                else np.empty(shape, dtype=_SAMPLE_DTYPE)
            )
            samples.setflags(write=False)

        tail_bytes = n_bytes - n_scans * row_bytes
        return Recording(
            path,
            info,
            samples,
            events,
            complete=(
                info.outcome is not None
                and info.outcome.status == RunStatus.COMPLETED
                and n_scans == committed == info.outcome.scans
                and tail_bytes == 0
                and journal_complete
            ),
            unverified_bytes=tail_bytes,
        )
    except (OSError, TypeError, ValueError, KeyError, OverflowError) as exc:
        raise RecordingError(f"Could not read recording {path}: {exc}") from exc


def _write_metadata(
    path: Path, run: RunInfo, outcome: RunOutcome | None = None
) -> None:
    metadata = {
        "format_version": _FORMAT_VERSION,
        "run_id": run.run_id,
        "stream": asdict(run.stream),
        "anchor_wall_ns": run.anchor_wall_ns,
        "anchor_perf_ns": run.anchor_perf_ns,
        "start_perf_ns": run.start_perf_ns,
        "clock_resolution_s": run.clock_resolution_s,
        "metadata": dict(run.metadata),
        "status": RunStatus.IN_PROGRESS,
        "scans": None,
        "stop_reason": None,
        "error": None,
    }
    if outcome is not None:
        metadata.update(asdict(outcome))
    temp = path / f".{_METADATA_FILE}.tmp"
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as file:
            json.dump(metadata, file, indent=2, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())

        # Windows can deny a replace briefly while another process has the file open.
        for attempt in range(10):
            try:
                temp.replace(path / _METADATA_FILE)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                sleep(0.05)
        _sync_directory(path)
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _read_metadata(data: dict[str, Any]) -> RecordingInfo:
    version = data["format_version"]
    if type(version) is not int or version != _FORMAT_VERSION:
        raise ValueError(f"Unsupported recording format version {version!r}.")

    status = RunStatus(data["status"])
    outcome = None
    if status != RunStatus.IN_PROGRESS:
        scans = data["scans"]
        if type(scans) is not int or scans < 0:
            raise ValueError("The recording has an invalid scan count.")
        outcome = RunOutcome(
            status=status,
            stop_reason=StopReason(data["stop_reason"]),
            scans=scans,
            error=data["error"],
        )

    stream = data["stream"]
    device = stream["device"]
    device["software"] = tuple(tuple(entry) for entry in device["software"])
    stream["device"] = DeviceInfo(**device)
    channels = []
    for channel in stream["channels"]:
        channel["range"] = VoltageRange(**channel["range"])
        channel["input_mode"] = InputMode(channel["input_mode"])
        channels.append(ChannelInfo(**channel))
    if not channels:
        raise ValueError("The recording has no channels.")
    stream["channels"] = tuple(channels)
    stream["sampling"] = SamplingKind(stream["sampling"])
    stream["clock"] = ClockSource(stream["clock"])
    if stream["channel_skew_s"] is not None:
        stream["channel_skew_s"] = tuple(stream["channel_skew_s"])
    before, after = data["start_perf_ns"]
    run = RunInfo(
        run_id=data["run_id"],
        stream=StreamInfo(**stream),
        anchor_wall_ns=data["anchor_wall_ns"],
        anchor_perf_ns=data["anchor_perf_ns"],
        start_perf_ns=(before, after),
        clock_resolution_s=tuple(
            (name, value) for name, value in data["clock_resolution_s"]
        ),
        metadata=data["metadata"],
    )
    return RecordingInfo(format_version=version, run=run, outcome=outcome)


def _read_events(path: Path) -> tuple[tuple[IntegrityEvent, ...], int | None, bool]:
    events: list[IntegrityEvent] = []
    committed = None
    with path.open("rb") as file:
        for line in file:
            if not line.endswith(b"\n"):
                return tuple(events), committed, False
            try:
                fields = json.loads(line)
                fields["kind"] = EventKind(fields["kind"])
                event = IntegrityEvent(**fields)
                if event.kind == EventKind.COMMIT:
                    count = event.details["scans_committed"]
                    if (
                        type(count) is not int
                        or count < (committed or 0)
                        or count != event.scan_index
                    ):
                        raise ValueError("Invalid scan count in a commit event.")
                    committed = count
            except (TypeError, ValueError, KeyError):
                return tuple(events), committed, False
            events.append(event)
    return tuple(events), committed, True
