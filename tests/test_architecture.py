"""Package boundaries (architecture §6.2) and import isolation (C1)."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src" / "daqforge"
THIRD_PARTY = {"numpy"}
VENDOR_SDKS = {"mcculw", "uldaq"}
GUI_LIBRARIES = {"PySide6", "PyQt5", "PyQt6", "pyqtgraph"}
# Each package may import itself, plus these packages.
ALLOWED_PACKAGES = {
    "core": set(),
    "acquisition": {"core"},
    "recording": {"core"},
    "drivers": {"core"},
    "cli": {"core", "acquisition", "recording", "drivers"},
}


def _imports(tree: ast.Module, package_dir: tuple[str, ...]) -> list[tuple[tuple[str, ...], bool]]:
    """Return each imported module as name parts, with whether it is a module-level import."""
    found: list[tuple[tuple[str, ...], bool]] = []

    def visit(node: ast.AST, module_level: bool) -> None:
        for child in ast.iter_child_nodes(node):
            nested = module_level and not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            if isinstance(child, ast.Import):
                found.extend((tuple(alias.name.split(".")), nested) for alias in child.names)
            elif isinstance(child, ast.ImportFrom):
                base = tuple(child.module.split(".")) if child.module else ()
                if child.level:
                    base = package_dir[: len(package_dir) - (child.level - 1)] + base
                if base == ("daqforge",):
                    found.extend(((*base, alias.name), nested) for alias in child.names)
                else:
                    found.append((base, nested))
            visit(child, nested)

    visit(tree, True)
    return found


def check_source(relative_path: Path, source: str) -> list[str]:
    """List the boundary violations in one module of the package."""
    parts = relative_path.parts
    package = parts[0] if len(parts) > 1 else ""
    package_dir = ("daqforge", *parts[:-1])
    problems = []
    for module, module_level in _imports(ast.parse(source), package_dir):
        top = module[0]
        where = f"{relative_path}: {'.'.join(module)}"
        if top in GUI_LIBRARIES:
            problems.append(f"{where} (no GUI library may be imported)")
        elif top in VENDOR_SDKS:
            in_vendor_module = relative_path.stem in {"_mcculw", "_uldaq"}
            if package != "drivers" or (module_level and not in_vendor_module):
                problems.append(f"{where} (vendor SDKs load lazily inside drivers only)")
        elif top == "daqforge":
            target = module[1] if len(module) > 1 else ""
            if target in {package, ""}:
                continue
            if package == "":
                if target == "cli" and relative_path.name != "__main__.py":
                    problems.append(f"{where} (only __main__ may import cli)")
            elif target not in ALLOWED_PACKAGES[package]:
                problems.append(f"{where} ({package} may not import {target})")
        elif top not in sys.stdlib_module_names and top not in THIRD_PARTY:
            problems.append(f"{where} (unexpected dependency)")
    return problems


def test_package_imports_follow_the_dependency_rules() -> None:
    modules = sorted(SOURCE.rglob("*.py"))
    assert modules

    problems = [
        problem
        for path in modules
        for problem in check_source(path.relative_to(SOURCE), path.read_text(encoding="utf-8"))
    ]

    assert problems == []


@pytest.mark.parametrize(
    ("path", "source", "expected"),
    [
        ("core/x.py", "from daqforge.acquisition import AcquisitionSession", "core may not import acquisition"),
        ("core/x.py", "from ..recording import RawRecorder", "core may not import recording"),
        ("acquisition/x.py", "import daqforge.recording.raw", "acquisition may not import recording"),
        ("recording/x.py", "from daqforge.drivers import simulated", "recording may not import drivers"),
        ("drivers/x.py", "from daqforge.cli.main import main", "drivers may not import cli"),
        ("__init__.py", "from .cli import main", "only __main__ may import cli"),
        ("core/x.py", "import PySide6", "no GUI library"),
        ("drivers/mcc/usb1808x.py", "import mcculw", "load lazily"),
        ("recording/x.py", "def f():\n    import uldaq", "load lazily"),
        ("core/x.py", "import requests", "unexpected dependency"),
    ],
)
def test_boundary_checker_reports_violations(path: str, source: str, expected: str) -> None:
    problems = check_source(Path(path), source)

    assert len(problems) == 1
    assert expected in problems[0]


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("core/x.py", "from .models import DeviceState\nimport numpy as np"),
        ("acquisition/x.py", "from daqforge.core.sink import Sink"),
        ("drivers/mcc/_mcculw.py", "import mcculw"),
        ("drivers/mcc/usb1808x.py", "def connect():\n    import mcculw"),
        ("__main__.py", "from daqforge.cli.main import main"),
        ("cli/main.py", "from daqforge.drivers.simulated import SimulatedDevice"),
    ],
)
def test_boundary_checker_accepts_allowed_imports(path: str, source: str) -> None:
    assert check_source(Path(path), source) == []


def test_importing_daqforge_loads_no_vendor_sdk_or_gui_library() -> None:
    script = """
import importlib
import pkgutil
import sys

import daqforge

assert "daqforge.cli" not in sys.modules, "import daqforge must not load the CLI"
for module in pkgutil.walk_packages(daqforge.__path__, "daqforge."):
    if not module.name.endswith(("._mcculw", "._uldaq", ".__main__")):
        importlib.import_module(module.name)

loaded = sorted(
    name for name in ("mcculw", "uldaq", "PySide6", "pyqtgraph") if name in sys.modules
)
assert not loaded, f"loaded: {loaded}"
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
