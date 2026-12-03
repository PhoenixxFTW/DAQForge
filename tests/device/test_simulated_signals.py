import numpy as np
import pytest

from daqforge.core.errors import InvalidConfigurationError
from daqforge.drivers.simulated import Constant, GapAt, Noise, OverrunAt, Sine, StallAt


def test_constant_holds_its_voltage() -> None:
    np.testing.assert_array_equal(Constant(1.5).samples(7, 3, 100.0), [1.5, 1.5, 1.5])


def test_sine_depends_on_scan_index_and_rate() -> None:
    sine = Sine(freq_hz=25.0, amplitude_v=2.0, offset_v=1.0)

    values = sine.samples(0, 4, 100.0)

    np.testing.assert_allclose(values, [1.0, 3.0, 1.0, -1.0], atol=1e-12)
    np.testing.assert_allclose(sine.samples(2, 2, 100.0), values[2:], atol=1e-12)


@pytest.mark.parametrize("signal", [Sine(7.0), Noise(0.5, seed=3)])
def test_signals_do_not_depend_on_batch_size(signal: Sine | Noise) -> None:
    whole = signal.samples(0, 1000, 1000.0)
    pieces = np.concatenate(
        [signal.samples(first, n, 1000.0) for first, n in [(0, 1), (1, 499), (500, 500)]]
    )

    np.testing.assert_array_equal(whole, pieces)


def test_noise_is_seeded_and_has_the_requested_spread() -> None:
    values = Noise(std_v=0.25, seed=1).samples(0, 100_000, 1000.0)

    assert abs(values.mean()) < 0.01
    assert values.std() == pytest.approx(0.25, rel=0.02)
    assert np.isfinite(values).all()
    assert not np.array_equal(values, Noise(std_v=0.25, seed=2).samples(0, 100_000, 1000.0))
    np.testing.assert_array_equal(values, Noise(std_v=0.25, seed=1).samples(0, 100_000, 1000.0))


@pytest.mark.parametrize(
    "build",
    [
        lambda: OverrunAt(-1),
        lambda: StallAt(0, 0.0),
        lambda: StallAt(0, float("inf")),
        lambda: GapAt(0, 0),
    ],
)
def test_invalid_faults_are_rejected(build: object) -> None:
    with pytest.raises(InvalidConfigurationError):
        build()  # type: ignore[operator]
