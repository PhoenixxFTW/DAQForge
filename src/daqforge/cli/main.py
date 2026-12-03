"""Check capture settings, record runs, and inspect recordings."""

import argparse
import sys
import traceback
from collections.abc import Sequence
from math import isfinite
from pathlib import Path

from daqforge.acquisition import AcquisitionSession
from daqforge.core.errors import (
    DAQError,
    DataLossError,
    InvalidConfigurationError,
    RecordingError,
    UnsupportedConfigurationError,
)
from daqforge.core.events import EventKind
from daqforge.core.models import (
    AnalogInputCapabilities,
    AnalogInputChannelSpec,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    InputMode,
    SamplingKind,
)
from daqforge.drivers.simulated import SimulatedDevice
from daqforge.recording import RawRecorder, export_csv, open_recording

from .config_file import VOLTAGE_RANGES, load_config


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="daqforge")
    parser.add_argument(
        "--debug", action="store_true", help="show tracebacks on failure"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="validate a TOML capture config")
    check.add_argument("config", type=Path)

    record = commands.add_parser(
        "record", help="record a simulator run from a TOML config"
    )
    record.add_argument("config", type=Path)
    record.add_argument(
        "--duration", type=float, metavar="S", help="override the duration in seconds"
    )
    record.add_argument("--label", help="override the recording label")

    info = commands.add_parser(
        "info", help="show recording status and integrity events"
    )
    info.add_argument("recording", type=Path)

    export = commands.add_parser(
        "export-csv", help="export verified scans from a recording"
    )
    export.add_argument("recording", type=Path)
    export.add_argument(
        "--out", type=Path, metavar="FILE", help="write to this new file"
    )

    args = parser.parse_args(argv)
    try:
        match args.command:
            case "check":
                output = _check(args.config)
            case "record":
                output = str(
                    _record(args.config, duration_s=args.duration, label=args.label)
                )
            case "info":
                output = _info(args.recording)
            case "export-csv":
                output = str(_export(args.recording, out=args.out))
    except DAQError as exc:
        if args.debug:
            traceback.print_exc()
        else:
            print(f"daqforge: {' '.join(str(exc).splitlines())}", file=sys.stderr)
        if isinstance(exc, DataLossError):
            return 3
        if isinstance(exc, (InvalidConfigurationError, UnsupportedConfigurationError)):
            return 2
        return 1
    except KeyboardInterrupt:
        print("daqforge: interrupted", file=sys.stderr)
        return 130

    print(output)
    return 0


def _check(path: Path) -> str:
    config = load_config(path)
    with _simulator(config.serial) as device:
        device.validate(config.acquisition)
        channels = ", ".join(channel.id for channel in config.acquisition.channels)
        return (
            f"Configuration valid for {device.info.name} ({device.info.serial_number}).\n"
            f"Channels: {channels}\n"
            f"Requested scan rate: {config.acquisition.scan_rate_hz} scans/s"
        )


def _record(config_path: Path, *, duration_s: float | None, label: str | None) -> Path:
    config = load_config(config_path)
    recorder = RawRecorder(
        config.output_dir, label=config.label if label is None else label
    )
    with _simulator(config.serial) as device:
        device.configure(config.acquisition)
        with AcquisitionSession(
            device,
            [recorder],
            stop_after_s=config.duration_s if duration_s is None else duration_s,
            metadata=config.metadata,
        ) as session:
            try:
                session.wait()
            except KeyboardInterrupt:
                session.request_stop()

    path = recorder.path
    if path is None:
        raise RecordingError("The run ended without a recording directory.")
    return path


def _info(path: Path) -> str:
    with open_recording(path) as recording:
        stream = recording.info.run.stream
        rate = stream.scan_rate_hz
        if not isinstance(rate, (float, int)) or not isfinite(rate) or rate <= 0:
            raise RecordingError("The recording has an invalid scan rate.")
        channels = ", ".join(channel.name for channel in stream.channels)
        lines = [
            f"Status: {recording.info.status}",
            f"Complete: {'yes' if recording.complete else 'no'}",
            f"Device: {stream.device.name} ({stream.device.serial_number})",
            f"Channels: {channels}",
            f"Actual scan rate: {rate} scans/s",
            f"Verified scans: {recording.n_scans}",
            f"Verified duration: {recording.n_scans / rate:.9g} s",
            f"Unverified bytes: {recording.unverified_bytes}",
        ]
        outcome = recording.info.outcome
        if outcome is not None:
            lines.append(f"Stop reason: {outcome.stop_reason}")
            if outcome.scans != recording.n_scans:
                lines.append(f"Scans at close: {outcome.scans}")
            if outcome.error is not None:
                lines.append(f"Error: {outcome.error}")

        events = [
            event for event in recording.events() if event.kind != EventKind.COMMIT
        ]
        if events:
            lines.append("Events")
            for event in events:
                index = (
                    "" if event.scan_index is None else f" at scan {event.scan_index}"
                )
                details = ", ".join(
                    f"{key}={value}" for key, value in event.details.items()
                )
                if details:
                    details = f" ({details})"
                lines.append(f"  {event.kind}{index}: {event.message}{details}")
        else:
            lines.append("Events: none")
        return "\n".join(lines)


def _export(path: Path, *, out: Path | None) -> Path:
    path = path.absolute()
    with open_recording(path) as recording:
        if out is None:
            out = path.parent / f"{path.name}.csv"
        return export_csv(recording, out)


def _simulator(serial: str) -> SimulatedDevice:
    info = DeviceInfo(
        name="DAQForge simulator",
        vendor="DAQForge",
        model="simulated",
        serial_number=serial,
        driver="simulated",
    )
    capabilities = DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=tuple(
                AnalogInputChannelSpec(
                    id=f"ai{column}", input_modes=frozenset(InputMode)
                )
                for column in range(8)
            ),
            ranges=tuple(VOLTAGE_RANGES.values()),
            resolution_bits=18,
            sampling=SamplingKind.SIMULTANEOUS,
            min_scan_rate_hz=0.01,
            max_scan_rate_hz=200_000.0,
            max_aggregate_rate_hz=None,
            clock_sources=frozenset({ClockSource.INTERNAL}),
        )
    )
    return SimulatedDevice(info, capabilities)
