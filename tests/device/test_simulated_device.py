import numpy as np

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
from daqforge.drivers.simulated import SimulatedDevice


def test_simulation_connect() -> None:
    limits = VoltageRange(-10.0, 10.0)
    device_info = DeviceInfo(
        name="Simulated Device", vendor="DAQForge", model="SimModel",
        serial_number="12345", driver="simulated",
    )
    capabilities = DeviceCapabilities(
        analog_input=AnalogInputCapabilities(
            channels=(AnalogInputChannelSpec(
                id="ai0", input_modes=frozenset({InputMode.SINGLE_ENDED}),
            ),),
            ranges=(limits,),
            resolution_bits=16,
            sampling=SamplingKind.SIMULTANEOUS,
            min_scan_rate_hz=1.0,
            max_scan_rate_hz=1000.0,
            max_aggregate_rate_hz=None,
            clock_sources=frozenset({ClockSource.INTERNAL}),
        ),
    )
    device = SimulatedDevice(device_info, capabilities)
    with device:
        assert device.state is DeviceState.CONNECTED
        stream = device.configure(AcquisitionConfig(
            channels=(ChannelConfig(id="ai0", range=limits),),
            scan_rate_hz=1000.0,
        ))
        device.start()
        first = device.read(2, timeout_s=0.0)
        second = device.read(3, timeout_s=0.0)
        assert first.stream is stream
        assert not first.data.flags.writeable
        assert second.first_index == first.next_index == 2
        np.testing.assert_array_equal(second.data[:, 0], [2.0, 3.0, 4.0])
        device.stop()
        device.start()
        assert device.read(1, timeout_s=0.0).first_index == 0

    # mypy keeps the narrowed state from inside the with block; the exit changed it
    final_state: DeviceState = DeviceState(device.state.value)
    assert final_state is DeviceState.DISCONNECTED
