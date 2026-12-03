"""An in-memory sink for short recordings and tests."""

from threading import Lock

import numpy as np
from numpy.typing import NDArray

from daqforge.core.errors import InvalidConfigurationError, RecordingError
from daqforge.core.events import IntegrityEvent
from daqforge.core.sink import RunInfo, RunOutcome
from daqforge.core.stream import SampleBatch

__all__ = ["MemoryRecorder"]


class MemoryRecorder:
    """Keep samples in memory for short runs."""

    def __init__(self, *, max_scans: int | None = None) -> None:
        # Validate max_scans. Throw an error if the value is bad
        if max_scans is not None and (not isinstance(max_scans, int) or isinstance(max_scans, bool) or max_scans < 0):
            raise InvalidConfigurationError("max_scans must be a nonnegative integer.")
        self._max_scans = max_scans
        self._run_info: RunInfo | None = None
        self._outcome: RunOutcome | None = None
        self._chunks: list[NDArray[np.float64]] = []
        self._events: list[IntegrityEvent] = []
        self._n_scans = 0
        self._lock = Lock()

    @property
    def run_info(self) -> RunInfo | None:
        with self._lock:
            return self._run_info

    @property
    def outcome(self) -> RunOutcome | None:
        with self._lock:
            return self._outcome

    def open(self, run: RunInfo) -> None:
        """Start a new recording run. This will reset all stored data and start fresh again. Throws an error if the recorder is open."""
        with self._lock:
            # Check if already open, if so, throw an error
            if self._run_info is not None and self._outcome is None:
                raise RecordingError("The memory recorder is already open.")
            self._run_info = run
            self._outcome = None
            # Clear all events and scan data
            self._chunks.clear()
            self._events.clear()
            self._n_scans = 0

    def _require_open(self) -> None:
        # TODO Useless method, could inline check in write/close
        if self._run_info is None or self._outcome is not None:
            raise RecordingError("The memory recorder is closed.")

    def write(self, batch: SampleBatch) -> None:
        """Add a batch of samples to _chunks in memory."""
        with self._lock:
            # Ensure the recorder is open
            self._require_open()
            # Since number of scans + batch.n_scans might exceed max so we use this to store that value and check later
            n_scans = self._n_scans + batch.n_scans
            if self._max_scans is not None and n_scans > self._max_scans:
                raise RecordingError(
                    f"Recording would exceed the {self._max_scans}-scan limit."
                )
            self._chunks.append(batch.data)
            self._n_scans = n_scans

    def write_event(self, event: IntegrityEvent) -> None:
        """Stores an integrity event in memory."""
        with self._lock:
            self._require_open()
            self._events.append(event)

    def close(self, outcome: RunOutcome) -> None:
        with self._lock:
            self._require_open()
            self._outcome = outcome

    def samples(self) -> NDArray[np.float64]:
        with self._lock:
            if self._run_info is None:
                raise RecordingError("The memory recorder has no run.")
            chunks = tuple(self._chunks)
            # This stores the number of channels
            n_channels = len(self._run_info.stream.channels)

        # If chunks contains data, concatenate them into a single array
        if chunks:
            data = np.concatenate(chunks, axis=0)
        else:
            data = np.empty((0, n_channels), dtype=np.float64)

        # Since we don't want the data array to be modified, we make it immutable (i.e read only)
        data.setflags(write=False)
        return data

    def events(self) -> tuple[IntegrityEvent, ...]:
        with self._lock:
            return tuple(self._events)
