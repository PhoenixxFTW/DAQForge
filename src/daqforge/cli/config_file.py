"""Read version 1 capture settings from TOML."""

import tomllib
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from daqforge.core.errors import InvalidConfigurationError
from daqforge.core.models import (
    AcquisitionConfig,
    ChannelConfig,
    InputMode,
    VoltageRange,
)

VOLTAGE_RANGES = {
    "bip10v": VoltageRange(-10.0, 10.0),
    "bip5v": VoltageRange(-5.0, 5.0),
    "uni10v": VoltageRange(0.0, 10.0),
    "uni5v": VoltageRange(0.0, 5.0),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class CaptureConfig:
    acquisition: AcquisitionConfig
    serial: str
    duration_s: float | None
    output_dir: Path
    label: str
    metadata: dict[str, str]


def load_config(path: Path) -> CaptureConfig:
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except (OSError, ValueError) as exc:
        raise InvalidConfigurationError(f"Could not read {path}: {exc}") from exc

    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise InvalidConfigurationError("schema_version must be 1.")
    _table(
        data, "config", {"schema_version", "device", "acquisition", "run", "metadata"}
    )

    device = _table(data.get("device"), "device", {"driver", "serial"})
    driver = device.get("driver")
    if driver != "simulated":
        raise InvalidConfigurationError(
            f"device.driver must be 'simulated', got {driver!r}."
        )
    serial = _text(device.get("serial", "SIM-0001"), "device.serial")

    acquisition = _table(
        data.get("acquisition"), "acquisition", {"scan_rate_hz", "channels"}
    )
    channel_data = acquisition.get("channels")
    if not isinstance(channel_data, list):
        raise InvalidConfigurationError(
            "acquisition.channels must be an array of tables."
        )
    config = AcquisitionConfig(
        channels=tuple(
            _channel(channel, index) for index, channel in enumerate(channel_data)
        ),
        scan_rate_hz=_positive_number(
            acquisition.get("scan_rate_hz"), "acquisition.scan_rate_hz"
        ),
    )

    run = _table(data.get("run", {}), "run", {"duration_s", "output_dir", "label"})
    duration_s = (
        _positive_number(run["duration_s"], "run.duration_s")
        if "duration_s" in run
        else None
    )
    output_dir = Path(_text(run.get("output_dir", "data"), "run.output_dir"))
    if not output_dir.is_absolute():
        output_dir = path.parent / output_dir
    metadata = _table(data.get("metadata", {}), "metadata")
    return CaptureConfig(
        acquisition=config,
        serial=serial,
        duration_s=duration_s,
        output_dir=output_dir,
        label=_text(run.get("label", ""), "run.label", allow_empty=True),
        metadata={
            key: _text(value, f"metadata.{key}", allow_empty=True)
            for key, value in metadata.items()
        },
    )


def _channel(value: object, index: int) -> ChannelConfig:
    field = f"acquisition.channels[{index}]"
    channel = _table(value, field, {"id", "name", "range", "input_mode"})
    range_name = _text(channel.get("range"), f"{field}.range")
    if range_name not in VOLTAGE_RANGES:
        allowed = ", ".join(VOLTAGE_RANGES)
        raise InvalidConfigurationError(f"{field}.range must be one of {allowed}.")
    mode = _text(
        channel.get("input_mode", InputMode.SINGLE_ENDED.value), f"{field}.input_mode"
    )
    try:
        input_mode = InputMode(mode)
    except ValueError as exc:
        raise InvalidConfigurationError(
            f"{field}.input_mode must be 'single_ended' or 'differential'."
        ) from exc
    return ChannelConfig(
        id=_text(channel.get("id"), f"{field}.id"),
        range=VOLTAGE_RANGES[range_name],
        name=_text(channel["name"], f"{field}.name") if "name" in channel else None,
        input_mode=input_mode,
    )


def _table(
    value: object, field: str, keys: set[str] | None = None
) -> dict[str, object]:
    if not isinstance(value, dict):
        raise InvalidConfigurationError(f"{field} must be a TOML table.")
    if keys is not None:
        extra = value.keys() - keys
        if extra:
            raise InvalidConfigurationError(
                f"Unknown fields in {field} ({', '.join(sorted(extra))})."
            )
    return value


def _text(value: object, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        expected = "a string" if allow_empty else "a nonempty string"
        raise InvalidConfigurationError(f"{field} must be {expected}.")
    return value


def _positive_number(value: object, field: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            pass
        else:
            if isfinite(number) and number > 0:
                return number
    raise InvalidConfigurationError(f"{field} must be finite and positive.")
