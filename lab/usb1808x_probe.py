"""Capture Universal Library status from a USB-1808X on Windows, macOS or Linux."""

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from math import ceil, isfinite
from pathlib import Path
from time import perf_counter, perf_counter_ns, sleep, time_ns
from types import ModuleType
from typing import Protocol, TextIO

_USB_1808X_PRODUCT_ID = 318
_BOARD = 0
_CHANNELS = 8
# Keep native scan buffers alive if every attempt to stop or release a scan fails.
_UNRELEASED_SCANS: list[tuple[object, object]] = []


class ProbeError(Exception):
    """The hardware probe could not finish."""


class DeviceDescriptor(Protocol):
    product_name: str
    product_id: int
    unique_id: str


@dataclass(frozen=True, slots=True)
class _Backend:
    error: type[Exception]
    inventory: Callable[[], Sequence[DeviceDescriptor]]
    scan: Callable[[DeviceDescriptor, argparse.Namespace, TextIO], None]


@dataclass(frozen=True, slots=True)
class _ScanStatus:
    name: str
    running: bool
    cur_count: int
    cur_index: int
    current_scan_count: int | None = None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list connected USB-1808X serial numbers")
    scan = commands.add_parser("scan", help="trace an eight-channel analog input scan")
    scan.add_argument("--serial", help="select a particular USB-1808X")
    scan.add_argument(
        "--rate-hz", type=float, default=1_000.0, help="scans per second per channel"
    )
    scan.add_argument("--duration-s", type=_seconds, default=10.0)
    scan.add_argument(
        "--poll-s", type=_seconds, default=0.01, help="status polling interval"
    )
    scan.add_argument(
        "--buffer-samples", type=int, help="total samples in the circular buffer"
    )
    scan.add_argument(
        "--stall-s", type=_seconds, help="pause polling once data starts arriving"
    )
    scan.add_argument("--out", type=Path, required=True, help="write a new JSONL trace")
    args = parser.parse_args(argv)
    if args.command == "scan":
        if not 0.023 <= args.rate_hz <= 200_000:
            scan.error("--rate-hz must be between 0.023 and 200000 scans/s.")
        if args.buffer_samples is None:
            samples = ceil(5 * _CHANNELS * args.rate_hz)
            args.buffer_samples = max(65_536, 1 << (samples - 1).bit_length())
        if not 0 < args.buffer_samples < 2**31 or args.buffer_samples % _CHANNELS:
            scan.error(
                "--buffer-samples must be a positive 32-bit count divisible by eight."
            )

    try:
        backend = _load_backend()
    except ProbeError as exc:
        print(exc, file=sys.stderr)
        return 1

    try:
        devices = [
            device
            for device in backend.inventory()
            if device.product_id == _USB_1808X_PRODUCT_ID
        ]
        if not devices:
            raise ProbeError("No USB-1808X was found by the Universal Library.")
        if args.command == "list":
            for device in devices:
                print(f"{device.product_name}\t{device.unique_id}")
            return 0

        device = _select_device(devices, args.serial)
        with args.out.open("x", encoding="utf-8", newline="\n", buffering=1) as trace:
            backend.scan(device, args, trace)
        print(args.out)
        return 0
    except (backend.error, OSError, ProbeError) as exc:
        print(f"USB-1808X probe: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("USB-1808X probe interrupted.", file=sys.stderr)
        return 130


def _load_backend() -> _Backend:
    if sys.platform in ("darwin", "linux"):
        uldaq = _load_uldaq()
        return _Backend(
            error=uldaq.ULException,
            inventory=lambda: uldaq.get_daq_device_inventory(uldaq.InterfaceType.USB),
            scan=partial(_scan_uldaq, uldaq),
        )
    ul, enums = _load_ul()
    return _Backend(
        error=ul.ULError,
        inventory=partial(_windows_inventory, ul, enums),
        scan=partial(_scan_windows, ul, enums),
    )


def _load_ul() -> tuple[ModuleType, ModuleType]:
    if sys.platform != "win32":
        raise ProbeError(
            "Run this probe on Windows, macOS or Linux with the USB-1808X connected."
        )
    try:
        return import_module("mcculw.ul"), import_module("mcculw.enums")
    except (ImportError, OSError, AttributeError, NameError) as exc:
        raise ProbeError(
            f"Could not load mcculw and the MCC Universal Library: {exc}"
        ) from exc


def _load_uldaq() -> ModuleType:
    try:
        return import_module("uldaq")
    except (ImportError, OSError, AttributeError) as exc:
        raise ProbeError(
            f"Could not load uldaq on {sys.platform}: {exc}. "
            "Install the native libuldaq library and the uldaq Python package as shown in README.md."
        ) from exc


def _windows_inventory(ul: ModuleType, enums: ModuleType) -> Sequence[DeviceDescriptor]:
    # The UL requires this to be the first call in the process.
    ul.ignore_instacal()
    devices: list[DeviceDescriptor] = ul.get_daq_device_inventory(
        enums.InterfaceType.USB
    )
    return devices


def _select_device(
    devices: Sequence[DeviceDescriptor], serial: str | None
) -> DeviceDescriptor:
    if serial is None and len(devices) == 1:
        return devices[0]
    for device in devices:
        if serial is not None and device.unique_id.casefold() == serial.casefold():
            return device
    available = ", ".join(device.unique_id for device in devices)
    raise ProbeError(
        f"Select a connected USB-1808X with --serial. Available serials: {available}."
    )


def _scan_windows(
    ul: ModuleType,
    enums: ModuleType,
    device: DeviceDescriptor,
    args: argparse.Namespace,
    trace: TextIO,
) -> None:
    function = enums.FunctionType.AIFUNCTION
    options = (
        enums.ScanOptions.CONTINUOUS
        | enums.ScanOptions.BACKGROUND
        | enums.ScanOptions.SCALEDATA
        | enums.ScanOptions.HIGHRESRATE
    )
    # HIGHRESRATE uses thousandths of a scan per second on both sides of the call.
    requested_rate = round(args.rate_hz * 1_000)
    _write_scan_attempt(
        trace,
        device,
        args,
        "mcculw",
        ul_rate_units=requested_rate,
        scan_options=int(options),
    )

    def read_status() -> _ScanStatus:
        status, cur_count, cur_index = ul.get_status(_BOARD, function)
        return _ScanStatus(
            status.name, status == enums.Status.RUNNING, cur_count, cur_index
        )

    operation = "create_daq_device"
    registered = False
    scan_attempted = False
    memhandle = None
    failed = False
    try:
        ul.create_daq_device(_BOARD, device)
        registered = True
        for firmware_type in (
            enums.FirmwareVersionType.MAIN,
            enums.FirmwareVersionType.FPGA,
        ):
            try:
                revision = ul.get_config_string(
                    enums.InfoType.BOARDINFO,
                    _BOARD,
                    firmware_type,
                    enums.BoardInfo.DEVVERSION,
                    64,
                )
            except ul.ULError as exc:
                _write(
                    trace,
                    "firmware_error",
                    firmware=firmware_type.name,
                    ul_error=exc.errorcode,
                    message=str(exc),
                )
            else:
                _write(trace, "firmware", firmware=firmware_type.name, version=revision)

        operation = "a_input_mode"
        ul.a_input_mode(_BOARD, enums.AnalogInputMode.DIFFERENTIAL)
        operation = "scaled_win_buf_alloc"
        memhandle = ul.scaled_win_buf_alloc(args.buffer_samples)
        if not memhandle:
            raise ProbeError("Could not allocate the scaled sample buffer.")
        operation = "a_in_scan"
        scan_attempted = True
        actual_rate = ul.a_in_scan(
            _BOARD,
            0,
            _CHANNELS - 1,
            args.buffer_samples,
            requested_rate,
            enums.ULRange.BIP10VOLTS,
            memhandle,
            options,
        )
        actual_hz = actual_rate / 1_000
        _write(
            trace, "scan_started", actual_rate_hz=actual_hz, ul_rate_units=actual_rate
        )
        if actual_hz <= 0:
            raise ProbeError("The Universal Library reported a nonpositive scan rate.")
        operation = "get_status"
        _poll(read_status, trace, args, actual_hz)
    except (ul.ULError, OSError, ProbeError, KeyboardInterrupt) as exc:
        failed = True
        _write(
            trace,
            "interrupted" if isinstance(exc, KeyboardInterrupt) else "error",
            operation=operation,
            ul_error=getattr(exc, "errorcode", None),
            message=str(exc),
        )
        raise
    finally:
        if registered:
            try:
                if scan_attempted:
                    operation = "stop_background"
                    ul.stop_background(_BOARD, function)
                # A driver that did not stop may still be writing to the buffer.
                if memhandle:
                    operation = "win_buf_free"
                    ul.win_buf_free(memhandle)
            except ul.ULError as exc:
                _write(
                    trace,
                    "cleanup_error",
                    operation=operation,
                    ul_error=exc.errorcode,
                    message=str(exc),
                )
                if not failed:
                    raise
            finally:
                ul.release_daq_device(_BOARD)

    _write(trace, "scan_finished")


def _scan_uldaq(
    uldaq: ModuleType,
    device: DeviceDescriptor,
    args: argparse.Namespace,
    trace: TextIO,
) -> None:
    samples_per_channel = args.buffer_samples // _CHANNELS
    options = uldaq.ScanOption.CONTINUOUS
    flags = uldaq.AInScanFlag.DEFAULT
    _write_scan_attempt(
        trace,
        device,
        args,
        "uldaq",
        samples_per_channel=samples_per_channel,
        scan_options=int(options),
        scan_flags=int(flags),
    )

    operation = "create_daq_device"
    daq_device = None
    buffer = None
    cleanup: list[tuple[str, Callable[[], None]]] = []
    scan_attempted = False
    failed = False
    try:
        daq_device = uldaq.DaqDevice(device)
        cleanup.append(("release", daq_device.release))
        operation = "connect"
        daq_device.connect()
        cleanup.insert(0, ("disconnect", daq_device.disconnect))

        operation = "get_ai_device"
        ai = daq_device.get_ai_device()
        if ai is None:
            raise ProbeError("The device did not expose an analog input subsystem.")
        operation = "get_config"
        config = daq_device.get_config()
        for label, firmware_type in (
            ("MAIN", uldaq.DevVersionType.FW_MAIN),
            ("FPGA", uldaq.DevVersionType.FPGA),
        ):
            try:
                revision = config.get_version(firmware_type)
            except uldaq.ULException as exc:
                _write(
                    trace,
                    "firmware_error",
                    firmware=label,
                    ul_error=exc.error_code,
                    message=str(exc),
                )
            else:
                _write(trace, "firmware", firmware=label, version=revision)

        operation = "create_float_buffer"
        buffer = uldaq.create_float_buffer(_CHANNELS, samples_per_channel)
        operation = "a_in_scan"
        scan_attempted = True
        cleanup.insert(0, ("scan_stop", ai.scan_stop))
        actual_hz = ai.a_in_scan(
            0,
            _CHANNELS - 1,
            uldaq.AiInputMode.DIFFERENTIAL,
            uldaq.Range.BIP10VOLTS,
            samples_per_channel,
            args.rate_hz,
            options,
            flags,
            buffer,
        )
        _write(trace, "scan_started", actual_rate_hz=actual_hz)
        if not isfinite(actual_hz) or actual_hz <= 0:
            raise ProbeError("The Universal Library reported an invalid scan rate.")

        def read_status() -> _ScanStatus:
            status, transfer = ai.get_scan_status()
            return _ScanStatus(
                status.name,
                status == uldaq.ScanStatus.RUNNING,
                transfer.current_total_count,
                transfer.current_index,
                transfer.current_scan_count,
            )

        operation = "get_scan_status"
        _poll(read_status, trace, args, actual_hz)
    except BaseException as exc:
        failed = True
        _write(
            trace,
            "interrupted" if isinstance(exc, KeyboardInterrupt) else "error",
            operation=operation,
            ul_error=getattr(exc, "error_code", None),
            message=str(exc),
        )
        raise
    finally:
        errors: list[tuple[str, BaseException]] = []
        scan_may_be_running = scan_attempted
        for operation, action in cleanup:
            try:
                action()
            except BaseException as exc:  # noqa: BLE001 - run the remaining native cleanup calls
                errors.append((operation, exc))
            else:
                scan_may_be_running = False
        if scan_may_be_running:
            _UNRELEASED_SCANS.append((daq_device, buffer))
        for operation, error in errors:
            _write(
                trace,
                "cleanup_error",
                operation=operation,
                ul_error=getattr(error, "error_code", None),
                message=str(error),
            )
        if errors and not failed:
            raise errors[0][1]

    _write(trace, "scan_finished")


def _poll(
    read_status: Callable[[], _ScanStatus],
    trace: TextIO,
    args: argparse.Namespace,
    actual_hz: float,
) -> None:
    start = perf_counter()
    end = start + args.duration_s
    stall_s = args.stall_s
    saw_samples = False
    while True:
        status = read_status()
        now = perf_counter()
        saw_samples = saw_samples or status.cur_count != 0
        extra = (
            {"current_scan_count": status.current_scan_count}
            if status.current_scan_count is not None
            else {}
        )
        _write(
            trace,
            "status",
            elapsed_s=now - start,
            status=status.name,
            cur_count=status.cur_count,
            cur_index=status.cur_index,
            actual_rate_hz=actual_hz,
            **extra,
        )
        if not status.running:
            raise ProbeError(
                "The background scan became idle before the probe stopped it."
            )
        if now >= end:
            if not saw_samples:
                raise ProbeError(
                    "The probe ended before the driver reported any samples."
                )
            return
        if saw_samples and stall_s is not None:
            _write(trace, "stall_started", duration_s=stall_s)
            sleep(stall_s)
            _write(trace, "stall_finished")
            stall_s = None
        else:
            sleep(min(args.poll_s, end - now))


def _write_scan_attempt(
    trace: TextIO,
    device: DeviceDescriptor,
    args: argparse.Namespace,
    backend: str,
    **options: object,
) -> None:
    try:
        sdk_version = version(backend)
    except PackageNotFoundError:
        sdk_version = "unknown"
    _write(
        trace,
        "scan_attempt",
        backend=backend,
        platform=sys.platform,
        wall_ns=time_ns(),
        product=device.product_name,
        product_id=device.product_id,
        serial=device.unique_id,
        python_version=sys.version.split()[0],
        channels=_CHANNELS,
        input_mode="differential",
        range="bip10v",
        requested_rate_hz=args.rate_hz,
        buffer_samples=args.buffer_samples,
        duration_s=args.duration_s,
        poll_s=args.poll_s,
        stall_s=args.stall_s,
        **{f"{backend}_version": sdk_version},
        **options,
    )


def _write(trace: TextIO, event: str, **fields: object) -> None:
    row = {"event": event, "host_perf_ns": perf_counter_ns(), **fields}
    trace.write(json.dumps(row) + "\n")


def _seconds(value: str) -> float:
    seconds = float(value)
    if not isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("seconds must be finite and positive")
    return seconds


if __name__ == "__main__":
    raise SystemExit(main())
