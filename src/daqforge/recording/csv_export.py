"""Export verified samples from a recording as CSV."""

import csv
import warnings
from contextlib import suppress
from math import isfinite
from operator import index
from pathlib import Path

from daqforge.core.errors import InvalidConfigurationError, RecordingError

from .raw import Recording

__all__ = ["export_csv"]

_EXCEL_MAX_ROWS = 1_048_576


def export_csv(
    recording: Recording, out: Path | str, *, start: int = 0, stop: int | None = None
) -> Path:
    """Export scans in [start, stop) with nominal device-clock time in seconds.

    By default, export every verified scan. The destination must be a new file.
    Finite sample values use 17 significant digits for a float64 round trip.
    """
    samples = recording.samples()
    try:
        start = index(start)
        stop = recording.n_scans if stop is None else index(stop)
    except TypeError as exc:
        raise InvalidConfigurationError(
            "start and stop must be integer scan indices."
        ) from exc
    if not 0 <= start <= stop <= recording.n_scans:
        raise InvalidConfigurationError(
            f"Scan range [{start}, {stop}) is outside the {recording.n_scans} verified scans."
        )

    stream = recording.info.run.stream
    rate = stream.scan_rate_hz
    if not isfinite(rate) or rate <= 0:
        raise RecordingError(
            "The recording needs a finite positive scan rate to export times."
        )
    channels = sorted(stream.channels, key=lambda channel: channel.column)
    if any(channel.column != column for column, channel in enumerate(channels)):
        raise RecordingError("Channel columns in the recording are invalid.")
    columns = [f"{channel.name}_{channel.unit}" for channel in channels]
    if stop - start + 1 > _EXCEL_MAX_ROWS:
        warnings.warn(
            f"The CSV exceeds Excel's {_EXCEL_MAX_ROWS:,}-row limit including the header.",
            stacklevel=2,
        )

    out = Path(out)
    try:
        file = out.open("x", encoding="utf-8", newline="")
        try:
            with file:
                writer = csv.writer(file, lineterminator="\r\n")
                writer.writerow(["scan_index", "time_s", *columns])
                for scan_index, row in enumerate(samples[start:stop], start=start):
                    values = [format(value, ".17g") for value in row]
                    writer.writerow(
                        [scan_index, format(scan_index / rate, ".17g"), *values]
                    )
        except BaseException:
            with suppress(OSError):
                out.unlink()
            raise
    except (OSError, csv.Error, UnicodeError) as exc:
        raise RecordingError(f"Could not export CSV to {out}: {exc}") from exc
    return out
