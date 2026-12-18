#!/usr/bin/env python3
"""Vendor the ``qvantum_client`` library into the integration, byte for byte.

Source of truth:  lib/src/qvantum_client/       (the ``qvantum-client`` package)
Vendored copy:    custom_components/qvantum/client/  (ships in the HACS zip)

The copy exists because the HACS zip is built from
``custom_components/qvantum/`` alone and must not require a pip install at
setup time. Edit the library, run ``--write``, commit both trees in the same
PR; ``tests/test_client_vendor_parity.py`` fails on any drift.

The file list is explicit on purpose: a directory sweep would copy whatever a
working checkout happens to contain (stale ``__pycache__``, local experiments)
into the integration and from there into a release asset.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPO_ROOT / "lib" / "src" / "qvantum_client"
TARGET_ROOT = REPO_ROOT / "custom_components" / "qvantum" / "client"

VENDORED_FILES: tuple[str, ...] = (
    "__init__.py",
    "constants.py",
    "exceptions.py",
    "models.py",
    "protocol.py",
    "py.typed",
    "cloud/__init__.py",
    "cloud/client.py",
    "cloud/endpoints.py",
    "modbus/__init__.py",
    "modbus/client.py",
    "modbus/device.py",
    "modbus/maps.py",
    "modbus/model.py",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check() -> list[str]:
    """Return every difference between the library source and the vendored copy."""
    problems: list[str] = []
    expected = set(VENDORED_FILES)
    for rel in VENDORED_FILES:
        source = SOURCE_ROOT / rel
        target = TARGET_ROOT / rel
        if not source.is_file():
            problems.append(f"missing in lib source: lib/src/qvantum_client/{rel}")
            continue
        if not target.is_file():
            problems.append(f"missing in vendored copy: custom_components/qvantum/client/{rel}")
            continue
        if _sha256(source) != _sha256(target):
            problems.append(f"differs: {rel}")
    if TARGET_ROOT.is_dir():
        for path in sorted(TARGET_ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(TARGET_ROOT).as_posix()
            if rel not in expected:
                problems.append(f"unexpected python file in vendored copy: {rel}")
    if SOURCE_ROOT.is_dir():
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(SOURCE_ROOT).as_posix()
            if rel not in expected:
                problems.append(f"library module not in VENDORED_FILES: {rel}")
    return problems


def sync() -> list[str]:
    """Copy the library source over the vendored tree. Returns files written."""
    written: list[str] = []
    for rel in VENDORED_FILES:
        source = SOURCE_ROOT / rel
        if not source.is_file():
            raise FileNotFoundError(f"missing in lib source: {source}")
        target = TARGET_ROOT / rel
        data = source.read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append(rel)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="verify the vendored copy matches the library (default)",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="copy the library source over the vendored copy",
    )
    args = parser.parse_args(argv)

    if args.write:
        written = sync()
        for rel in written:
            print(f"synced {rel}")
        if not written:
            print("vendored copy already matches the library")
        return 0

    problems = check()
    for problem in problems:
        print(problem)
    if problems:
        print("run: python scripts/sync_vendored_client.py --write")
        return 1
    print(f"vendored copy matches the library ({len(VENDORED_FILES)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
