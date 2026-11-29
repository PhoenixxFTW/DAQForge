from importlib import import_module


def test_package_imports() -> None:
    import_module("daqforge")

def test_simulated_device_import() -> None:
    simulated_module = import_module("daqforge.drivers.simulated")
    assert hasattr(simulated_module, "SimulatedDevice"), "SimuldatedDevice class should be present in the simulated module"