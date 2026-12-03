import csv
import subprocess
import sys
from pathlib import Path

import pytest

from daqforge.acquisition import AcquisitionSession, RunResult
from daqforge.cli.main import main
from daqforge.core.sink import StopReason
from daqforge.recording import open_recording

_CONFIG = """\
schema_version = 1

[device]
driver = "simulated"
serial = "SIM-CLI"

[acquisition]
scan_rate_hz = 100
channels = [
  { id = "ai1", name = "input", range = "bip5v", input_mode = "differential" },
  { id = "ai0", name = "counter", range = "bip10v" },
]

[run]
duration_s = 0.03
output_dir = "data"
label = "trial"

[metadata]
operator = "AJ"
"""


def test_record_and_export_from_the_terminal(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config = config_dir / "capture.toml"
    config.write_text(_CONFIG, encoding="utf-8")

    recorded = subprocess.run(
        [sys.executable, "-m", "daqforge", "record", str(config)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert recorded.returncode == 0, recorded.stderr
    recording_dir = Path(recorded.stdout.strip())
    assert recording_dir.parent == config_dir / "data"
    assert recording_dir.name.endswith("_trial")
    with open_recording(recording_dir) as recording:
        assert recording.complete
        assert recording.n_scans == 3
        assert recording.info.run.metadata == {"operator": "AJ"}
        assert recording.info.run.stream.device.serial_number == "SIM-CLI"

    csv_path = tmp_path / "capture.csv"
    exported = subprocess.run(
        [
            sys.executable,
            "-m",
            "daqforge",
            "export-csv",
            str(recording_dir),
            "--out",
            str(csv_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert exported.returncode == 0, exported.stderr
    assert Path(exported.stdout.strip()) == csv_path
    with csv_path.open(encoding="utf-8", newline="") as file:
        header, *rows = csv.reader(file)
    assert header == ["scan_index", "time_s", "input_V", "counter_V"]
    assert [[float(value) for value in row] for row in rows] == [
        [0, 0.0, 0.0, 0.0],
        [1, 0.01, 1.0, 1.0],
        [2, 0.02, 2.0, 2.0],
    ]


def test_record_overrides_and_default_export_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "capture.toml"
    config.write_text(_CONFIG, encoding="utf-8")

    assert (
        main(["record", str(config), "--duration", "0.045", "--label", "override"]) == 0
    )
    recording_dir = Path(capsys.readouterr().out.strip())
    assert recording_dir.name.endswith("_override")
    with open_recording(recording_dir) as recording:
        assert recording.n_scans == 5

    assert main(["export-csv", str(recording_dir)]) == 0
    csv_path = Path(capsys.readouterr().out.strip())
    assert csv_path == recording_dir.parent / f"{recording_dir.name}.csv"
    assert csv_path.is_file()


def test_invalid_run_key_is_reported_before_recording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "capture.toml"
    config.write_text(_CONFIG.replace("duration_s", "duraton_s"), encoding="utf-8")

    assert main(["record", str(config)]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "Unknown fields in run (duraton_s)" in output.err
    assert not (tmp_path / "data").exists()


def test_check_validates_the_device_without_creating_a_recording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "capture.toml"
    config.write_text(_CONFIG, encoding="utf-8")

    assert main(["check", str(config)]) == 0
    output = capsys.readouterr()
    assert "Configuration valid for DAQForge simulator (SIM-CLI)" in output.out
    assert "Channels: ai1, ai0" in output.out
    assert not (tmp_path / "data").exists()

    config.write_text(_CONFIG.replace('id = "ai1"', 'id = "ai9"'), encoding="utf-8")
    assert main(["check", str(config)]) == 2
    assert "Unknown input channel 'ai9'" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_info_reports_events_and_unverified_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "capture.toml"
    config.write_text(_CONFIG, encoding="utf-8")
    assert main(["record", str(config)]) == 0
    path = Path(capsys.readouterr().out.strip())

    with (path / "samples.f64").open("ab") as file:
        file.write(b"\x00" * 8)

    assert main(["info", str(path)]) == 0
    output = capsys.readouterr().out
    assert "Status: completed" in output
    assert "Complete: no" in output
    assert "Actual scan rate: 100.0 scans/s" in output
    assert "Verified scans: 3" in output
    assert "Unverified bytes: 8" in output
    assert "started at scan 0" in output
    assert "stopped at scan 3" in output


def test_ctrl_c_finishes_the_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "capture.toml"
    config.write_text(_CONFIG.replace("duration_s = 0.03\n", ""), encoding="utf-8")
    original_wait = AcquisitionSession.wait
    interrupted = False

    def wait(
        session: AcquisitionSession, timeout_s: float | None = None
    ) -> RunResult | None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        return original_wait(session, timeout_s)

    monkeypatch.setattr(AcquisitionSession, "wait", wait)

    assert main(["record", str(config)]) == 0
    recording_dir = Path(capsys.readouterr().out.strip())
    with open_recording(recording_dir) as recording:
        assert recording.complete
        assert recording.info.outcome is not None
        assert recording.info.outcome.stop_reason == StopReason.REQUESTED
