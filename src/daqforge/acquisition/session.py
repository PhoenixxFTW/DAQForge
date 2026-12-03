"""Stream scans from a configured device to recording sinks."""

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, isfinite
from threading import Condition, Thread
from time import get_clock_info, perf_counter, perf_counter_ns, time_ns
from typing import Self
from uuid import uuid4

from daqforge.core.device import DAQDevice
from daqforge.core.errors import (
    AcquisitionError,
    AcquisitionTimeoutError,
    DAQError,
    DataLossError,
    DeviceDisconnectedError,
    DiscontinuityError,
    InvalidConfigurationError,
    InvalidStateError,
    OverrunError,
    RecordingError,
)
from daqforge.core.events import EventKind, IntegrityEvent
from daqforge.core.models import DeviceState
from daqforge.core.sink import RunInfo, RunOutcome, RunStatus, Sink, StopReason
from daqforge.core.stream import SampleBatch, StreamInfo

from .monitor import MonitorTap

__all__ = ["AcquisitionSession", "Progress", "RunResult"]

_POLL_S = 0.1
_NS_PER_S = 1_000_000_000
_ANCHOR_INTERVAL_NS = 60_000_000_000


# Dedicated classes for session state and results
@dataclass(frozen=True, slots=True, kw_only=True)
class Progress:
    scans_acquired: int
    scans_written: int
    queue_depth: int
    elapsed_s: float
    event_count: int

# Stores the results of a run
@dataclass(frozen=True, slots=True, kw_only=True)
class RunResult:
    run_id: str
    outcome: RunOutcome
    events: tuple[IntegrityEvent, ...]
    tap_drops: int


# Internal read plan for the device
@dataclass(frozen=True, slots=True)
class _ReadPlan:
    scan_limit: int | None
    batch_scans: int
    queue_capacity: int
    timeout_s: float


# Plan for reading from the device
@dataclass(slots=True)
class _OpenSink:
    sink: Sink
    scans: int = 0
    events_written: int | None = 0


class AcquisitionSession:
    """Record from a configured device in the background, once per session.

    Durations round up to whole scans at the actual device rate. A stop
    request lets the current read finish and the writer drain the queue.
    A blocked device or sink remains with its worker after a shutdown timeout.
    """

    def __init__(
        self,
        device: DAQDevice,                          # Device to acquire from
        sinks: Sequence[Sink],                      # Sequence of sinks to write to
        *,                                          # Keyword-only arguments
        stop_after_scans: int | None = None,        # Max number of scans to complete before stopping
        stop_after_s: float | None = None,          # Max duration in seconds
        taps: Sequence[MonitorTap] = (),            # Monitor taps to attach
        metadata: Mapping[str, str] | None = None,  # Extra info to store with the run
        batch_s: float = 0.1,                       # Batch duration
        queue_s: float = 2.0,                       # Queue size in seconds
        read_timeout_s: float | None = None,        # Read timeout in seconds
        shutdown_timeout_s: float = 5.0,            # Shutdown timeout in seconds
    ) -> None:
        # A session can run only once, so the settings are fixed when its created
        if stop_after_scans is not None:
            if stop_after_s is not None:
                raise InvalidConfigurationError("Choose either a scan count or a duration.")
            # Throws an error if stop_after_scans is invalid (not an int, a bool or < 1) # TODO we have this same safety gate multilpe times, this could just be a regular static function
            if (not isinstance(stop_after_scans, int) or isinstance(stop_after_scans, bool) or stop_after_scans < 1):
                raise InvalidConfigurationError(
                    "stop_after_scans must be a positive integer."
                )

        # Check positive and finite values
        for name, value in (("stop_after_s", stop_after_s),("batch_s", batch_s),("queue_s", queue_s),("shutdown_timeout_s", shutdown_timeout_s),):
            # Quick safety gate to ensure values are positive and finite
            if value is not None and (not isfinite(value) or value <= 0):
                raise InvalidConfigurationError(f"{name} must be finite and positive.")

        # Validate read timeout
        if read_timeout_s is not None and (not isfinite(read_timeout_s) or read_timeout_s < 0):
            raise InvalidConfigurationError("read_timeout_s must be finite and nonnegative.")

        # Initialize session state
        self._device = device
        self._sinks = tuple(sinks)
        self._taps = tuple(taps)
        self._metadata = dict(metadata) if metadata is not None else {}
        self._stop_after_scans = stop_after_scans
        self._stop_after_s = stop_after_s
        self._batch_s = batch_s
        self._queue_s = queue_s
        self._read_timeout_s = read_timeout_s
        self._shutdown_timeout_s = shutdown_timeout_s
        self._run_id = str(uuid4())

        # Workers share this state but release the lock whenever they do device or sink I/O
        self._condition = Condition()
        self._plan: _ReadPlan | None = None
        self._queue: deque[SampleBatch] = deque()
        self._events: list[IntegrityEvent] = []
        self._failure: DAQError | None = None
        self._started_ns: int | None = None
        self._finished_ns: int | None = None
        self._device_deadline: float | None = None
        self._acquisition_done = False
        self._shutdown_timed_out = False
        self._stop_requested = False
        self._writer_failed = False
        self._writer_activity_at = 0.0
        self._scans_acquired = 0
        self._scans_written = 0
        self._tap_drops = 0

    def start(self) -> None:
        """Start the session and return while acquisition runs in the background."""
        worker = None
        try:
            with self._condition:
                if self._started_ns is not None:
                    raise InvalidStateError(
                        "An acquisition session can only be started once."
                    )
                # Set the state of this session to that of the device itself
                state = self._device.state
                if state != DeviceState.CONFIGURED:
                    raise InvalidStateError(f"Device is {state}. Expected configured.")
                stream = self._device.stream
                plan = self._make_read_plan(stream)
                # Create the acquisition worker thread
                worker = Thread(
                    target=self._acquire, # Call the _acquire method in the thread itself
                    args=(stream, plan),  # Pass in the stream and plan args
                    name="daqforge-acquisition", # Name of the thread itself. 
                    daemon=True, # Don't keep the process alive after the main program exits
                )
                self._plan = plan
                self._started_ns = perf_counter_ns()
                try:
                    # Start the worker thread 
                    worker.start()
                except RuntimeError as exc:
                    self._device_error("start acquisition worker", exc)
                    self._finish()
                    assert self._failure is not None
                    raise self._failure from exc
        except KeyboardInterrupt as exc:
            if worker is not None:
                self._stop_and_wait(exc)
            raise

    def request_stop(self) -> None:
        """Ask an active run to stop. Safe to call from any thread."""
        with self._condition:
            plan = self._plan
            if plan is None or self._device_deadline is not None:
                return
            if self._finished_ns is not None or self._scans_acquired == plan.scan_limit:
                return
            self._stop_requested = True
            # Give the current read time to finish and let the writer drain queued batches
            self._start_shutdown()
            # Store the event for audit purposes
            self._add_event(EventKind.STOP_REQUESTED, "A stop was requested.")

    def wait(self, timeout_s: float | None = None) -> RunResult | None:
        """Return the result or raise the run's error. Return None while still active."""
        # Wait for the run to finish or timeout
        if timeout_s is not None and (not isfinite(timeout_s) or timeout_s < 0):
            raise InvalidConfigurationError("timeout_s must be finite and nonnegative.")
        
        # Compute the deadline for waiting (if any)
        deadline = None if timeout_s is None else perf_counter() + timeout_s
        with self._condition:
            if self._started_ns is None:
                raise InvalidStateError("Start the acquisition session before waiting.")
            while self._finished_ns is None:
                if self._shutdown_expired():
                    break
                if not self._wait_for_change(deadline):
                    return None

            if self._failure is not None:
                raise self._failure
            # Determine which scan count to use
            scans = self._scans_written if self._sinks else self._scans_acquired
            # Build the result object with the chosen scan count
            return RunResult(
                run_id=self._run_id,
                outcome=self._outcome(scans),
                events=tuple(self._events),
                tap_drops=self._tap_drops,
            )

    def run(self) -> RunResult:
        """Start and wait, requesting shutdown if the caller is interrupted."""
        # Start the acquisition thread itself
        self.start()
        try:
            # Wait until done or interrupted (THIS BLOCKS THE CALLING THREAD)
            result = self.wait()
        except DAQError:
            raise
        except BaseException as exc:
            self._stop_and_wait(exc)
            raise
        assert result is not None
        return result

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, traceback: object) -> None:
        self._stop_and_wait(exc)

    @property
    def progress(self) -> Progress:
        """Report the current acquisition and recording counts without blocking workers."""
        with self._condition:
            if self._started_ns is None:
                elapsed_s = 0.0
            else:
                # Calculate elapsed time in seconds depending on per_counter_ns
                end_ns = (
                    self._finished_ns
                    if self._finished_ns is not None
                    else perf_counter_ns()
                )
                # Use finished time if available, else current time
                elapsed_s = (end_ns - self._started_ns) / _NS_PER_S
            return Progress(
                scans_acquired=self._scans_acquired,
                scans_written=self._scans_written,
                queue_depth=len(self._queue),
                elapsed_s=elapsed_s,
                event_count=len(self._events),
            )

    def _stop_and_wait(self, original: BaseException | None) -> None:
        self.request_stop()
        try:
            self.wait()
        except BaseException as exc:
            if original is None:
                raise
            if exc is not original:
                original.add_note(f"Acquisition shutdown also reported: {exc}")

    def _make_read_plan(self, stream: StreamInfo) -> _ReadPlan:
        """Create a read plan for the stream."""
        # Turn user-friendly timing and duration settings into device read sizes.
        rate = stream.scan_rate_hz
        if not isfinite(rate) or rate <= 0 or stream.max_read_scans < 1:
            raise InvalidConfigurationError(
                "The stream needs a positive rate and read limit."
            )
        if not isfinite(stream.min_latency_s) or stream.min_latency_s < 0:
            raise InvalidConfigurationError(
                "The stream latency floor must be finite and nonnegative."
            )

        limit = self._stop_after_scans
        if self._stop_after_s is not None:
            # Round duration-based stops up to whole scans, even for odd values like 0.07 seconds at 100 Hz.
            limit = ceil(Fraction(str(self._stop_after_s)) * Fraction(str(rate)))
        batch_scans = max(1, round(min(self._batch_s * rate, stream.max_read_scans)))
        if limit is not None:
            batch_scans = min(batch_scans, limit)
        batch_duration_s = batch_scans / rate
        queue_batches = self._queue_s / batch_duration_s
        timeout_s = self._read_timeout_s
        if timeout_s is None:
            timeout_s = max(1.0, 3 * batch_duration_s, stream.min_latency_s)
        if not isfinite(queue_batches) or not isfinite(timeout_s):
            raise InvalidConfigurationError(
                "The stream settings require a finite queue and timeout."
            )
        return _ReadPlan(limit, batch_scans, max(1, ceil(queue_batches)), timeout_s)

    def _acquire(self, stream: StreamInfo, plan: _ReadPlan) -> None:
        # One worker owns the device, while a separate writer handles all recording sinks.
        writer_started = False
        operation = "start device"
        try:
            wall_ns = time_ns()
            before_ns = perf_counter_ns()
            try:
                self._device.start()
            except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                after_ns = perf_counter_ns()
                self._device_error(operation, exc)
            else:
                after_ns = perf_counter_ns()
                with self._condition:
                    self._add_event(EventKind.STARTED, "Acquisition started.")

            run = RunInfo(
                run_id=self._run_id,
                stream=stream,
                anchor_wall_ns=wall_ns,
                anchor_perf_ns=before_ns,
                start_perf_ns=(before_ns, after_ns),
                clock_resolution_s=tuple(
                    (name, get_clock_info(name).resolution)
                    for name in ("time", "perf_counter")
                ),
                metadata=self._metadata,
            )
            operation = "start recording worker"
            writer = Thread(
                target=self._write, args=(run,), name="daqforge-writer", daemon=True
            )
            writer.start()
            writer_started = True
            operation = "read device"
            self._read_batches(stream, plan, before_ns + _ANCHOR_INTERVAL_NS)
        except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
            self._device_error(operation, exc)
        finally:
            # The writer gets a deadline even if device.stop() hangs.
            with self._condition:
                self._device_deadline = perf_counter() + self._shutdown_timeout_s
                self._condition.notify_all()
            try:
                if self._device.state == DeviceState.RUNNING:
                    self._device.stop()
            except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                self._device_error("stop device", exc)
            finally:
                with self._condition:
                    self._acquisition_done = True
                    if not writer_started:
                        self._finish()
                    self._condition.notify_all()

    def _read_batches(
        self, stream: StreamInfo, plan: _ReadPlan, next_anchor_ns: int
    ) -> None:
        while True:
            with self._condition:
                expected_index = self._scans_acquired
                if self._stop_requested or self._failure is not None:
                    return
                n_scans = plan.batch_scans
                if plan.scan_limit is not None:
                    n_scans = min(n_scans, plan.scan_limit - expected_index)
                    if n_scans == 0:
                        return

            batch = self._device.read(n_scans, plan.timeout_s)
            if batch.first_index != expected_index:
                raise DiscontinuityError(expected_index, batch.first_index)
            if batch.n_scans != n_scans:
                raise DataLossError(
                    f"Requested {n_scans} scans, received {batch.n_scans}."
                )
            # A batch from another stream would make timing and channel data misleading.
            if batch.stream is not stream and batch.stream != stream:
                raise DataLossError(
                    "The device returned a batch from a different stream."
                )

            with self._condition:
                if self._failure is not None:
                    return
                self._scans_acquired = batch.next_index
                self._tap_drops += sum(tap._offer(batch) for tap in self._taps)
                if perf_counter_ns() >= next_anchor_ns:
                    wall_ns = time_ns()
                    anchor_ns = perf_counter_ns()
                    self._add_event(
                        EventKind.CLOCK_ANCHOR,
                        "Captured a host clock anchor.",
                        details={
                            "anchor_wall_ns": wall_ns,
                            "anchor_perf_ns": anchor_ns,
                        },
                    )
                    next_anchor_ns = anchor_ns + _ANCHOR_INTERVAL_NS
                if not self._enqueue(batch, plan.queue_capacity):
                    return

    def _enqueue(self, batch: SampleBatch, capacity: int) -> bool:
        # Give the writer time to catch up before treating a full queue as failure.
        if len(self._queue) == capacity:
            started = perf_counter()
            while len(self._queue) == capacity and not self._writer_failed:
                deadline = (
                    max(started, self._writer_activity_at) + self._shutdown_timeout_s
                )
                if not self._wait_for_change(deadline):
                    break
            blocked_s = perf_counter() - started
            if (
                blocked_s >= _POLL_S
                or self._writer_failed
                or len(self._queue) == capacity
            ):
                self._add_event(
                    EventKind.BACKPRESSURE,
                    "The recording queue was full.",
                    scan_index=batch.first_index,
                    details={"blocked_s": blocked_s},
                )
            if len(self._queue) == capacity and not self._writer_failed:
                self._recording_error(
                    "queue batch",
                    RecordingError(
                        f"The recording queue stayed full for {blocked_s:.3g} s."
                    ),
                )
        if self._writer_failed:
            return False
        self._queue.append(batch)
        self._condition.notify_all()
        return True

    def _write(self, run: RunInfo) -> None:
        # Open sinks in order, then keep their calls serial on this writer thread.
        opened: list[_OpenSink] = []
        try:
            for sink in self._sinks:
                with self._condition:
                    if self._writer_failed:
                        break
                    self._writer_activity_at = perf_counter()
                try:
                    sink.open(run)
                except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                    self._recording_error("open", exc, sink=sink)
                    break
                opened.append(_OpenSink(sink))
            self._write_batches(opened)
        except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
            self._recording_error("write", exc)
        finally:
            try:
                self._close_sinks(opened)
            except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                self._recording_error("finalize recording", exc)
            finally:
                with self._condition:
                    self._finish()

    def _write_batches(self, opened: list[_OpenSink]) -> None:
        while True:
            for record in opened:
                self._write_events(record)
            with self._condition:
                if self._queue:
                    batch = self._queue.popleft()
                    self._condition.notify_all()
                elif self._acquisition_done:
                    return
                else:
                    if not self._wait_for_change(self._device_deadline):
                        self._device_error(
                            "stop device",
                            AcquisitionError(
                                "The acquisition worker did not finish before its shutdown deadline."
                            ),
                        )
                        return
                    continue

            for record in opened:
                with self._condition:
                    if self._writer_failed:
                        break
                    self._writer_activity_at = perf_counter()
                try:
                    record.sink.write(batch)
                except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                    self._recording_error(
                        "write", exc, sink=record.sink, scan_index=batch.first_index
                    )
                    break
                record.scans += batch.n_scans
            else:
                if opened:
                    with self._condition:
                        self._scans_written = batch.next_index

    def _write_events(self, record: _OpenSink) -> None:
        if record.events_written is None:
            return
        with self._condition:
            events = self._events[record.events_written :]
        for event in events:
            with self._condition:
                self._writer_activity_at = perf_counter()
            try:
                record.sink.write_event(event)
            except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                self._recording_error("write event", exc, sink=record.sink)
                record.events_written = None
                return
        record.events_written += len(events)

    def _close_sinks(self, opened: list[_OpenSink]) -> None:
        # Flush final events before closing each sink with the run outcome.
        with self._condition:
            if self._tap_drops:
                self._add_event(
                    EventKind.TAP_DROPS,
                    "Monitor taps dropped batches.",
                    details={"dropped_batches": self._tap_drops},
                )
            self._add_event(EventKind.STOPPED, "Acquisition ended.")

        # An error writing the final events should affect every sink's outcome.
        for record in opened:
            self._write_events(record)
        for record in opened:
            # Include failures reported by sinks closed earlier in this loop.
            self._write_events(record)
            with self._condition:
                outcome = self._outcome(record.scans)
                self._writer_activity_at = perf_counter()
            try:
                record.sink.close(outcome)
            except BaseException as exc:  # noqa: BLE001 - transport worker errors to wait()
                self._recording_error("close", exc, sink=record.sink)

    def _outcome(self, scans: int) -> RunOutcome:
        if self._failure is not None:
            return RunOutcome(
                status=RunStatus.FAILED,
                stop_reason=StopReason.ERROR,
                scans=scans,
                error=str(self._failure),
            )
        return RunOutcome(
            status=RunStatus.COMPLETED,
            stop_reason=StopReason.REQUESTED
            if self._stop_requested
            else StopReason.SCAN_COUNT,
            scans=scans,
        )

    def _start_shutdown(self) -> None:
        if self._device_deadline is not None:
            return
        assert self._plan is not None
        # A read that was already in progress still has its full timeout.
        self._device_deadline = (
            perf_counter() + self._plan.timeout_s + self._shutdown_timeout_s
        )

    def _shutdown_expired(self) -> bool:
        # Treat a stalled worker separately from a normal, already-finished run.
        if self._shutdown_timed_out:
            return True
        if self._device_deadline is None:
            return False

        # Give the writer time to drain the queue and close its sinks.
        writer_deadline = max(self._device_deadline, self._writer_activity_at)
        if perf_counter() < writer_deadline + self._shutdown_timeout_s:
            return False

        self._shutdown_timed_out = True
        if self._acquisition_done:
            writer_error = RecordingError(
                "The recording writer stalled during shutdown."
            )
            self._recording_error("finish shutdown", writer_error)
        else:
            self._writer_failed = True
            self._queue.clear()
            device_error = AcquisitionError(
                "The acquisition worker stalled during shutdown."
            )
            self._device_error("finish shutdown", device_error)
        return True

    def _wait_for_change(self, deadline: float | None) -> bool:
        timeout_s = (
            _POLL_S if deadline is None else min(_POLL_S, deadline - perf_counter())
        )
        if timeout_s <= 0:
            return False
        self._condition.wait(timeout_s)
        return True

    def _finish(self) -> None:
        self._finished_ns = perf_counter_ns()
        self._condition.notify_all()

    def _device_error(self, operation: str, exc: BaseException) -> None:
        error = (
            exc
            if isinstance(exc, DAQError)
            else AcquisitionError(f"Could not {operation}: {exc}")
        )
        if error is not exc:
            error.__cause__ = exc
        details: dict[str, str | int | float] = {"operation": operation}
        if isinstance(exc, OverrunError):
            kind = EventKind.OVERRUN
        elif isinstance(exc, DataLossError):
            kind = EventKind.DISCONTINUITY
            if isinstance(exc, DiscontinuityError):
                details.update(
                    expected_index=exc.expected_index, actual_index=exc.actual_index
                )
        elif isinstance(exc, AcquisitionTimeoutError):
            kind = EventKind.TIMEOUT
        elif isinstance(exc, DeviceDisconnectedError):
            kind = EventKind.DISCONNECTED
        else:
            kind = EventKind.DEVICE_ERROR
        self._fail(error, kind, details=details)

    def _recording_error(
        self,
        operation: str,
        exc: BaseException,
        *,
        sink: Sink | None = None,
        scan_index: int | None = None,
    ) -> None:
        details = {"operation": operation}
        if sink is not None:
            details["sink"] = type(sink).__name__
        error = (
            exc
            if isinstance(exc, RecordingError)
            else RecordingError(f"Could not {operation}: {exc}")
        )
        if error is not exc:
            error.__cause__ = exc
        with self._condition:
            self._writer_failed = True
            self._queue.clear()
            self._fail(
                error, EventKind.SINK_ERROR, details=details, scan_index=scan_index
            )

    def _fail(
        self,
        error: DAQError,
        kind: EventKind,
        *,
        details: Mapping[str, str | int | float],
        scan_index: int | None = None,
    ) -> None:
        with self._condition:
            if self._finished_ns is not None:
                return
            if self._failure is None:
                self._failure = error
            elif error is not self._failure:
                self._failure.add_note(str(error))
            self._start_shutdown()
            self._add_event(kind, str(error), scan_index=scan_index, details=details)

    def _add_event(
        self,
        kind: EventKind,
        message: str,
        *,
        scan_index: int | None = None,
        details: Mapping[str, str | int | float] | None = None,
    ) -> None:
        self._events.append(
            IntegrityEvent(
                kind=kind,
                scan_index=self._scans_acquired if scan_index is None else scan_index,
                host_perf_ns=perf_counter_ns(),
                message=message,
                details=details if details is not None else {},
            )
        )
        self._condition.notify_all()
