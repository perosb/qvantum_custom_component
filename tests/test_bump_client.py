"""Unit tests for the qvantum-client dependency bump script.

The script is CI tooling, loaded by path; network and gh calls are
monkeypatched, and file updates run in a temporary copy of the three pins.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / ".github"
    / "scripts"
    / "bump_client.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("bump_client", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def bumper():
    return _load_module()


def _write_repo(root: Path, requirement: str = "qvantum-client[cloud,modbus]>=0.1.1,<0.2") -> Path:
    manifest = root / "custom_components" / "qvantum" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {"domain": "qvantum", "requirements": ["modbus-connection>=4.10.0,<5.0.0", requirement]},
            indent=4,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "requirements.txt").write_text(
        f"modbus-connection>=4.10.0,<5.0.0\n{requirement}\n", encoding="utf-8"
    )
    (root / "requirements-test.txt").write_text(
        f"pytest>=7\n{requirement}\n", encoding="utf-8"
    )
    return root


def test_requirement_line_keeps_the_0x_minor_ceiling_and_major_after_1(bumper):
    assert bumper.requirement_line("0.1.2") == "qvantum-client[cloud,modbus]>=0.1.2,<0.2"
    assert bumper.requirement_line("0.2.0") == "qvantum-client[cloud,modbus]>=0.2.0,<0.3"
    assert bumper.requirement_line("1.4.3") == "qvantum-client[cloud,modbus]>=1.4.3,<2"


def test_floor_and_ceiling_parse_the_requirement(bumper):
    assert bumper.floor_and_ceiling("qvantum-client[cloud,modbus]>=0.1.1,<0.2") == ("0.1.1", "0.2")
    with pytest.raises(ValueError):
        bumper.floor_and_ceiling("qvantum-client==0.1.1")


def test_read_pins_returns_the_shared_requirement(bumper, tmp_path):
    _write_repo(tmp_path)
    assert bumper.read_pins(tmp_path) == "qvantum-client[cloud,modbus]>=0.1.1,<0.2"


def test_read_pins_rejects_disagreeing_files(bumper, tmp_path):
    _write_repo(tmp_path)
    (tmp_path / "requirements-test.txt").write_text(
        "pytest>=7\nqvantum-client[cloud,modbus]>=0.1.0,<0.2\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="pins disagree"):
        bumper.read_pins(tmp_path)


def test_apply_update_rewrites_all_three_files(bumper, tmp_path):
    _write_repo(tmp_path)
    requirement = bumper.requirement_line("0.1.2")
    bumper.apply_update(requirement, tmp_path)

    assert bumper.read_pins(tmp_path) == requirement
    manifest = json.loads(
        (tmp_path / "custom_components" / "qvantum" / "manifest.json").read_text()
    )
    assert manifest["requirements"][0] == "modbus-connection>=4.10.0,<5.0.0"
    assert manifest["requirements"][1] == requirement
    assert requirement in (tmp_path / "requirements.txt").read_text()
    assert requirement in (tmp_path / "requirements-test.txt").read_text()


def test_versions_between_picks_newer_releases_and_orders_them(bumper):
    releases = ["0.1.0", "0.1.1", "0.1.2", "0.1.10", "0.2.0", "1.0.0", "not-a-version"]
    assert bumper.versions_between("0.1.1", "0.1.10", releases) == ["0.1.2", "0.1.10"]
    assert bumper.versions_between("0.1.1", "0.2.0", releases) == ["0.1.2", "0.1.10", "0.2.0"]


FULL_NOTES = """## What's Changed
* feat(modbus): expose the pump's own total power by @perosb in https://github.com/x/y/pull/5
* fix(cloud): retry token refresh by @perosb in https://github.com/x/y/pull/6

**Full Changelog**: https://github.com/x/y/compare/a...b
"""


def test_note_bullets_extracts_only_bullets(bumper):
    assert bumper.note_bullets(FULL_NOTES) == [
        "feat(modbus): expose the pump's own total power by @perosb in https://github.com/x/y/pull/5",
        "fix(cloud): retry token refresh by @perosb in https://github.com/x/y/pull/6",
    ]


def test_classify_picks_feat_fix_or_chore_from_the_notes(bumper):
    assert bumper.classify({"0.1.3": FULL_NOTES}) == "feat"
    assert bumper.classify({"0.1.3": "## What's Changed\n* fix: stop the retry loop\n"}) == "fix"
    assert bumper.classify({"0.1.3": "## What's Changed\n* chore: sort imports\n"}) == "chore"
    assert bumper.classify({"0.1.3": "## New features\n- something\n"}) == "feat"
    assert bumper.classify({}) == "chore"


def test_build_pr_body_carries_release_notes_as_nested_summary_bullets(bumper):
    body = bumper.build_pr_body(
        "qvantum-client[cloud,modbus]>=0.1.1,<0.2",
        "qvantum-client[cloud,modbus]>=0.1.2,<0.2",
        "0.1.2",
        {"0.1.2": FULL_NOTES},
    )
    assert "## Summary" in body
    assert "Bump `qvantum-client` from 0.1.1 to 0.1.2" in body
    assert "`qvantum-client` 0.1.2 changes:" in body
    assert "  - feat(modbus): expose the pump's own total power" in body
    assert "  - fix(cloud): retry token refresh" in body
    assert "## Test plan" in body


def test_main_noops_when_the_pin_is_current(bumper, tmp_path, monkeypatch):
    _write_repo(tmp_path)
    monkeypatch.setattr(bumper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(bumper, "fetch_latest_version", lambda: "0.1.1")
    output = tmp_path / "gh-output.txt"
    assert bumper.main(["--github-output", str(output)]) == 0
    assert "changed=false" in output.read_text()
    assert bumper.read_pins(tmp_path) == "qvantum-client[cloud,modbus]>=0.1.1,<0.2"


def test_main_updates_pins_and_writes_body_and_outputs(bumper, tmp_path, monkeypatch):
    _write_repo(tmp_path)
    body_file = tmp_path / "pr_body.md"
    output = tmp_path / "gh-output.txt"
    monkeypatch.setattr(bumper, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(bumper, "fetch_latest_version", lambda: "0.1.3")
    monkeypatch.setattr(bumper, "fetch_published_versions", lambda: ["0.1.1", "0.1.2", "0.1.3"])
    monkeypatch.setattr(bumper, "fetch_release_body", lambda version: FULL_NOTES)

    assert (
        bumper.main(
            ["--body-out", str(body_file), "--github-output", str(output)]
        )
        == 0
    )
    assert bumper.read_pins(tmp_path) == "qvantum-client[cloud,modbus]>=0.1.3,<0.2"
    body = body_file.read_text()
    assert "qvantum-client` 0.1.2 changes:" in body
    assert "qvantum-client` 0.1.3 changes:" in body
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert outputs["changed"] == "true"
    assert outputs["version"] == "0.1.3"
    assert outputs["branch"] == "chore/bump-qvantum-client-0.1.3"
    assert outputs["title"] == "feat(client): bump qvantum-client to 0.1.3"


def test_fetch_release_body_tries_v_prefix_then_historical_lib_v(bumper, monkeypatch):
    calls = []
    bodies = {"v0.1.3": "new layout", "lib-v0.1.2": "old layout"}

    def fake_run(cmd, **kwargs):
        tag = cmd[3]
        calls.append(tag)
        if tag not in bodies:
            raise bumper.subprocess.CalledProcessError(1, cmd)
        return type("Done", (), {"stdout": bodies[tag]})()

    monkeypatch.setattr(bumper.subprocess, "run", fake_run)
    assert bumper.fetch_release_body("0.1.3") == "new layout"
    assert calls == ["v0.1.3"]
    calls.clear()
    assert bumper.fetch_release_body("0.1.2") == "old layout"
    assert calls == ["v0.1.2", "lib-v0.1.2"]
    calls.clear()
    assert bumper.fetch_release_body("9.9.9") == ""
