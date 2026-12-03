"""A bounded live view of recent acquisition batches."""

from collections import deque
from threading import Lock

from daqforge.core.errors import InvalidConfigurationError
from daqforge.core.stream import SampleBatch

__all__ = ["MonitorTap"]


class MonitorTap:
    """Keep the most recent batches for live display."""

    def __init__(self, max_batches: int = 20) -> None:
        """Create a new tap with a maximum number of batches to retain."""
        # Throw an error if max_batches isn't entirely an integer, or its a boolean or if the value is below 1
        if (not isinstance(max_batches, int) or isinstance(max_batches, bool) or max_batches < 1):
            raise InvalidConfigurationError("max_batches must be a positive integer.")

        # Set batches to a deque
        self._batches: deque[SampleBatch] = deque(maxlen=max_batches)
        self._dropped_batches = 0
        # Make sure to lock the MonitorTap so that its thread safe
        self._lock = Lock()

    def _offer(self, batch: SampleBatch) -> bool:
        # Using the lock to ensure thread safety (both offer and drain could potentially happen at the same time and we dont want any race conditions)
        with self._lock:
            # deque evicts silently, so detect a full buffer before appending.
            dropped = len(self._batches) == self._batches.maxlen
            self._batches.append(batch)
            self._dropped_batches += dropped
            return dropped

    def drain(self) -> list[SampleBatch]:
        """Return all currently buffered batches in order and empty the buffer."""
        with self._lock:
            # Swap the queue while locked so a new batch can't be lost in the drain
            batches = self._batches
            self._batches = deque(maxlen=batches.maxlen)
        return list(batches)

    @property
    def dropped_batches(self) -> int:
        # Return the count of batches dropped so far
        with self._lock:
            return self._dropped_batches
