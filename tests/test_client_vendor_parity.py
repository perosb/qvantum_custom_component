"""The vendored client copy is generated from lib/src/qvantum_client.

``scripts/sync_vendored_client.py`` is the only supported way to change the
copy under ``custom_components/qvantum/client``: edit the library, run the
script with ``--write``, commit both trees. These tests make a hand edit — or a
stray module in the copy — fail in CI instead of drifting silently.
"""

from __future__ import annotations

import ast
from pathlib import Path

from scripts import sync_vendored_client as sync

INTEGRATION_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "qvantum"
)


def test_vendored_client_matches_lib_source():
    problems = sync.check()
    assert problems == [], (
        "vendored copy differs from lib/src/qvantum_client; "
        "run: python scripts/sync_vendored_client.py --write\n" + "\n".join(problems)
    )


def test_integration_does_not_import_the_toplevel_distribution():
    """Until manifest.json requires qvantum-client, HA must use the vendored tree.

    A top-level ``import qvantum_client`` would mean two module objects for the
    same classes whenever the distribution happens to be installed (a developer
    venv, a future manifest entry), and ``isinstance`` across that boundary is
    false. The flip to the distribution is a deliberate PR that updates this
    guard and removes the vendored tree together.
    """
    offenders: list[str] = []
    for path in sorted(INTEGRATION_ROOT.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(INTEGRATION_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name == "qvantum_client" or name.startswith("qvantum_client."):
                        offenders.append(f"{rel}: import {name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level == 0 and (
                    module == "qvantum_client" or module.startswith("qvantum_client.")
                ):
                    offenders.append(f"{rel}: from {module} import ...")
    assert offenders == []
