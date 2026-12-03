import json
import sys
from enum import IntEnum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from lab import usb1808x_probe as probe


class VendorError(Exception):
    def __init__(self, errorcode: int, message: str) -> None:
        super().__init__(message)
        self.errorcode = errorcode


class MacVendorError(Exception):
    def __init__(self, error_code: int, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class Status(IntEnum):
    RUNNING = 1


class Firmware(IntEnum):
    MAIN = 0
    FPGA = 3


class MacFirmware(IntEnum):
    FW_MAIN = 0
    FPGA = 1


def _mock_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(probe, "perf_counter", lambda: now)
    monkeypatch.setattr(probe, "sleep", advance)


@pytest.fixture
def ul(monkeypatch: pytest.MonkeyPatch) -> Mock:
    ul = Mock()
    ul.ULError = VendorError
    ul.get_daq_device_inventory.return_value = [
        SimpleNamespace(product_id=318, product_name="USB-1808X", unique_id="LAB-42"),
    ]
    ul.get_config_string.side_effect = ["1.00", "2.00"]
    ul.scaled_win_buf_alloc.return_value = 17
    ul.a_in_scan.return_value = 200_000_000
    enums = SimpleNamespace(
        InterfaceType=SimpleNamespace(USB=1),
        FunctionType=SimpleNamespace(AIFUNCTION=1),
        ScanOptions=SimpleNamespace(
            BACKGROUND=1, CONTINUOUS=2, SCALEDATA=16, HIGHRESRATE=0x200000
        ),
        AnalogInputMode=SimpleNamespace(DIFFERENTIAL=0),
        ULRange=SimpleNamespace(BIP10VOLTS=1),
        InfoType=SimpleNamespace(BOARDINFO=2),
        BoardInfo=SimpleNamespace(DEVVERSION=359),
        FirmwareVersionType=Firmware,
        Status=Status,
    )
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(probe, "_load_ul", lambda: (ul, enums))
    _mock_clock(monkeypatch)
    return ul


@pytest.fixture(params=["darwin", "linux"])
def uldaq(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Mock:
    sdk = Mock()
    sdk.ULException = MacVendorError
    sdk.get_daq_device_inventory.return_value = [
        SimpleNamespace(product_id=318, product_name="USB-1808X", unique_id="MAC-42"),
    ]
    sdk.InterfaceType = SimpleNamespace(USB=1)
    sdk.ScanOption = SimpleNamespace(CONTINUOUS=8)
    sdk.AiInputMode = SimpleNamespace(DIFFERENTIAL=1)
    sdk.Range = SimpleNamespace(BIP10VOLTS=5)
    sdk.AInScanFlag = SimpleNamespace(DEFAULT=0)
    sdk.DevVersionType = MacFirmware
    sdk.ScanStatus = Status
    daq = sdk.DaqDevice.return_value
    daq.get_config.return_value.get_version.side_effect = ["1.00", "2.00"]
    daq.get_ai_device.return_value.a_in_scan.return_value = 1234.5625

    def import_driver(name: str) -> Mock:
        assert name == "uldaq"
        return sdk

    monkeypatch.setattr(sys, "platform", request.param)
    monkeypatch.setattr(probe, "import_module", import_driver)
    _mock_clock(monkeypatch)
    return sdk


def test_probe_logs_signed_count_and_cleans_up(tmp_path: Path, ul: Mock) -> None:
    ul.get_status.side_effect = [
        (Status.RUNNING, 2**31 - 128, 1_016),
        (Status.RUNNING, -(2**31) + 128, 1_272),
    ]
    path = tmp_path / "wrap.jsonl"

    assert (
        probe.main(
            [
                "scan",
                "--serial",
                "lab-42",
                "--rate-hz",
                "200000",
                "--duration-s",
                "0.02",
                "--stall-s",
                "0.02",
                "--out",
                str(path),
            ]
        )
        == 0
    )
    calls = [call[0] for call in ul.method_calls]
    assert calls[:2] == ["ignore_instacal", "get_daq_device_inventory"]
    assert calls[-3:] == ["stop_background", "win_buf_free", "release_daq_device"]
    ul.a_in_scan.assert_called_once_with(
        0, 0, 7, 8_388_608, 200_000_000, 1, 17, 0x200013
    )
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["backend"] == "mcculw"
    assert [row["cur_count"] for row in rows if row["event"] == "status"] == [
        2**31 - 128,
        -(2**31) + 128,
    ]
    assert [row["event"] for row in rows][-4:] == [
        "stall_started",
        "stall_finished",
        "status",
        "scan_finished",
    ]
    assert rows[-2]["actual_rate_hz"] == 200_000.0


def test_probe_records_a_disconnect_even_if_stop_fails(
    tmp_path: Path, ul: Mock
) -> None:
    ul.get_status.side_effect = VendorError(161, "Device no longer responding")
    ul.stop_background.side_effect = VendorError(1, "Invalid board number")
    path = tmp_path / "disconnect.jsonl"

    assert probe.main(["scan", "--out", str(path)]) == 1
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [(row["event"], row["operation"], row["ul_error"]) for row in rows[-2:]] == [
        ("error", "get_status", 161),
        ("cleanup_error", "stop_background", 1),
    ]
    ul.win_buf_free.assert_not_called()
    ul.release_daq_device.assert_called_once_with(0)


def test_uldaq_lists_the_device_without_opening_it(
    uldaq: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    assert probe.main(["list"]) == 0
    assert capsys.readouterr().out.strip() == "USB-1808X\tMAC-42"
    uldaq.get_daq_device_inventory.assert_called_once_with(1)
    uldaq.DaqDevice.assert_not_called()


def test_uldaq_probe_uses_per_channel_buffer_and_native_counts(
    tmp_path: Path, uldaq: Mock
) -> None:
    daq = uldaq.DaqDevice.return_value
    ai = daq.get_ai_device.return_value
    cleanup = Mock()
    cleanup.attach_mock(ai.scan_stop, "stop")
    cleanup.attach_mock(daq.disconnect, "disconnect")
    cleanup.attach_mock(daq.release, "release")
    ai.get_scan_status.side_effect = [
        (
            Status.RUNNING,
            SimpleNamespace(
                current_total_count=count,
                current_index=index,
                current_scan_count=count // 8,
            ),
        )
        for count, index in [(2**31 - 128, 16_248), (2**31 + 128, 120)]
    ]
    path = tmp_path / "mac.jsonl"
    assert (
        probe.main(
            [
                "scan",
                "--serial",
                "mac-42",
                "--rate-hz",
                "1234.567",
                "--duration-s",
                "0.02",
                "--stall-s",
                "0.02",
                "--buffer-samples",
                "16384",
                "--out",
                str(path),
            ]
        )
        == 0
    )

    uldaq.create_float_buffer.assert_called_once_with(8, 2_048)
    ai.a_in_scan.assert_called_once_with(
        0, 7, 1, 5, 2_048, 1234.567, 8, 0, uldaq.create_float_buffer.return_value
    )
    assert cleanup.mock_calls == [call.stop(), call.disconnect(), call.release()]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["backend"] == "uldaq"
    status_rows = [row for row in rows if row["event"] == "status"]
    assert [row["cur_count"] for row in status_rows] == [2**31 - 128, 2**31 + 128]
    assert status_rows[-1]["current_scan_count"] == (2**31 + 128) // 8
    assert status_rows[-1]["cur_index"] == 120
    assert status_rows[-1]["actual_rate_hz"] == 1234.5625


def test_uldaq_releases_after_status_and_stop_failures(
    tmp_path: Path, uldaq: Mock
) -> None:
    daq = uldaq.DaqDevice.return_value
    ai = daq.get_ai_device.return_value
    ai.get_scan_status.side_effect = MacVendorError(7, "Device disconnected")
    ai.scan_stop.side_effect = MacVendorError(8, "Device no longer responding")
    path = tmp_path / "mac-disconnect.jsonl"

    assert probe.main(["scan", "--out", str(path)]) == 1
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [(row["event"], row["operation"], row["ul_error"]) for row in rows[-2:]] == [
        ("error", "get_scan_status", 7),
        ("cleanup_error", "scan_stop", 8),
    ]
    daq.disconnect.assert_called_once_with()
    daq.release.assert_called_once_with()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_uldaq_reports_missing_native_library(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
) -> None:
    def missing_library(name: str) -> Mock:
        assert name == "uldaq"
        raise OSError("libuldaq could not be loaded")

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(probe, "import_module", missing_library)
    assert probe.main(["list"]) == 1
    err = capsys.readouterr().err
    assert f"Could not load uldaq on {platform}" in err
    assert "Install the native libuldaq library" in err
