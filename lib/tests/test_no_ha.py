"""The library must stay free of Home Assistant and of its own transports at import.

The AST walk is the same guard the Home Assistant integration carried for its
vendored copy: no module under ``qvantum_client`` may import ``homeassistant``
or ``custom_components``, and no relative import may climb above the package
root. Importing the bare package must not pull ``aiohttp`` or
``modbus_connection`` via the ``cloud``/``modbus`` subpackages.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "qvantum_client"


def _env() -> dict[str, str]:
    """Subprocesses do not inherit pytest's `pythonpath`; add `src` explicitly."""
    env = os.environ.copy()
    src = str(PACKAGE_ROOT.parent)
    env["PYTHONPATH"] = f"{src}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src
    return env


def _is_forbidden_absolute(name: str) -> bool:
    return (
        name == "homeassistant"
        or name.startswith("homeassistant.")
        or name == "custom_components"
        or name.startswith("custom_components.")
    )


def _import_leaks(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    depth = len(path.relative_to(PACKAGE_ROOT).parts) - 1
    max_relative_level = depth + 1
    leaks: list[str] = []
    rel = path.relative_to(PACKAGE_ROOT.parent)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_absolute(alias.name):
                    leaks.append(f"{rel}:{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level > max_relative_level:
                leaks.append(f"{rel}:relative-level-{node.level}")
            module = node.module or ""
            if module and _is_forbidden_absolute(module):
                leaks.append(f"{rel}:{module}")
    return leaks


def test_library_does_not_import_homeassistant():
    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    assert py_files, f"no Python files under {PACKAGE_ROOT}"
    leaks: list[str] = []
    for path in py_files:
        leaks.extend(_import_leaks(path))
    assert leaks == []


def test_importing_the_package_does_not_import_its_transports():
    """`import qvantum_client` must not pull aiohttp or modbus_connection."""
    code = (
        "import sys; import qvantum_client; "
        "bad = [m for m in sys.modules if m in "
        "('qvantum_client.cloud', 'qvantum_client.modbus', 'aiohttp', 'modbus_connection')]; "
        "print(','.join(sorted(bad)))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=_env()
    )
    assert proc.stdout.strip() == ""


def test_importing_each_transport_works_on_its_own():
    """Each transport subpackage imports without the other's dependency."""
    cloud = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, qvantum_client.cloud; "
            "print('modbus_connection' in sys.modules, 'qvantum_client.modbus' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_env(),
    )
    assert cloud.stdout.strip() == "False False"
    modbus = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, qvantum_client.modbus; "
            "print('aiohttp' in sys.modules, 'qvantum_client.cloud' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_env(),
    )
    assert modbus.stdout.strip() == "False False"
