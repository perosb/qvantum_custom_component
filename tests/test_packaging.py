"""Package-content assertions for the HACS release zip.

The release workflow zips the whole ``custom_components/qvantum`` directory into
``qvantum.zip``. Anything tracked there ships to every HACS installation, so
test fixtures must live under ``tests/``.
"""

from __future__ import annotations

from pathlib import Path

COMPONENT_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "qvantum"


def test_test_data_lives_outside_the_hacs_package() -> None:
    """Test fixtures are not part of the integration shipped in qvantum.zip."""
    assert not (COMPONENT_DIR / "test_data").exists()
    assert (Path(__file__).resolve().parent / "test_data").is_dir()
