"""Run from the repository root with PYTHONPATH=src python -m lab.simulated_device."""

from daqforge.core.errors import InvalidStateError
from daqforge.core.models import (
    AcquisitionConfig,
    AnalogInputCapabilities,
    AnalogInputChannelSpec,
    ChannelConfig,
    ClockSource,
    DeviceCapabilities,
    DeviceInfo,
    DeviceState,
    InputMode,
    SamplingKind,
    VoltageRange,
)
from daqforge.drivers.simulated import Counter, SimulatedDevice


# Used as a testing script for the SimulatedDevice class. This givens us a bit more control over testing each functionality while the actual tests stay under /tests/
def main() -> None:
    # For now, we stick with a range between -10, and 10 volts
    voltage_range = VoltageRange(-10.0, 10.0)
    # Only using two channels for this example, but the SimulatedDevice can support more
    channel_ids = ("ai0", "ai1")
    
    scan_rate = 100.0  # scans per second
    
    info = DeviceInfo(
        name = "Lab simulator",
        vendor = "DAQForge",
        model = "SimModel",
        serial_number = "LAB-001",
        driver = "simulated",
    )
    capabilities = DeviceCapabilities(
        analog_input = AnalogInputCapabilities(
            channels = tuple(
                AnalogInputChannelSpec(
                    id = channel_id,
                    input_modes = frozenset({InputMode.SINGLE_ENDED}),
                )
                for channel_id in channel_ids
            ),
            ranges = (voltage_range,),
            resolution_bits = 16,
            sampling = SamplingKind.SIMULTANEOUS,
            min_scan_rate_hz = 1.0,
            max_scan_rate_hz = 1000.0,
            max_aggregate_rate_hz = None,
            clock_sources = frozenset({ClockSource.INTERNAL}),
        )
    )
    config = AcquisitionConfig(
        channels = tuple(
            ChannelConfig(id = channel_id, range = voltage_range)
            for channel_id in channel_ids
        ),
        scan_rate_hz = scan_rate,
    )
    device = SimulatedDevice(info, capabilities, signals={"ai1": Counter(step_v = 0.5)})

    print(f"Initial state: {device.state}")
    with device:  # Calls connect() on entry and disconnect() on exit.
        print(f"Connected to {device.info.name} ({device.info.serial_number})")
        device.validate(config)
        assert device.state is DeviceState.CONNECTED
        stream = device.configure(config)
        print(f"Configured {channel_ids} at {stream.scan_rate_hz:g} scans/s")

        try:
            device.read(1, timeout_s = 0.0)
        except InvalidStateError as error:
            print(f"Read before start was rejected: {error}")
        else:
            raise AssertionError("Reading before start should raise InvalidStateError.")

        device.start()
        first = device.read(3, timeout_s = 0.0)
        second = device.read(2, timeout_s = 0.0)

        for batch in (first, second):
            print(f"Scans {batch.first_index} through {batch.next_index - 1}")
            print(batch.data)

        assert first.data.tolist() == [[0.0, 0.0], [1.0, 0.5], [2.0, 1.0]]
        assert second.first_index == first.next_index
        assert second.data.tolist() == [[3.0, 1.5], [4.0, 2.0]]

        device.stop()
        assert device.state is DeviceState.CONFIGURED
        device.start()

        restarted = device.read(1, timeout_s = 0.0)

        assert restarted.first_index == 0
        print(f"First scan after restarting: {restarted.data[0]}")

        device.stop()

    assert device.state is DeviceState.DISCONNECTED
    print(f"Final state: {device.state}. All checks passed.")


if __name__ == "__main__":
    main()
