#!/usr/bin/env python3
"""Open a bump PR for ``qvantum-client`` when a newer release is on PyPI.

The pins live in ``manifest.json``, ``requirements.txt`` and
``requirements-test.txt`` and must stay in sync; this script raises the floor to
the newest PyPI version (keeping the same 0.x ceiling rule) and builds a PR body
whose ``## Summary`` carries the client's GitHub Release notes, so the
integration's per-release changelog includes the client changes.

Pure helpers are tested in ``tests/test_bump_client.py``. Network, ``gh`` and
file writes happen only in the functions at the bottom.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIENT_REPO = "perosb/qvantum-client"
PACKAGE = "qvantum-client"
EXTRAS = "cloud,modbus"
TAG_PREFIXES = ("v", "lib-v")  # v* since the library left this repo; lib-v0.1.2 is historical

_PACKAGE_RE = re.compile(rf"^{re.escape(PACKAGE)}(?:\[[^\]]*\])?>=[^,\s]+,<[^\s]+$")
_FLOOR_RE = re.compile(rf"{re.escape(PACKAGE)}(?:\[[^\]]*\])?>=\s*([^,\s]+)\s*,\s*<\s*([^\s]+)")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_NOTE_CHANGE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:feat|perf)(?:\([^)]*\))?:\s*", re.IGNORECASE
)
_NOTE_FIX_RE = re.compile(r"^\s*(?:[-*+]\s+)?fix(?:\([^)]*\))?:\s*", re.IGNORECASE)
_NOTE_FEATURE_HEADING_RE = re.compile(r"^\s*#+\s*(?:new features|features|added)\b", re.IGNORECASE)
_NOTE_FIX_HEADING_RE = re.compile(r"^\s*#+\s*(?:bug fixes|fixes|fixed)\b", re.IGNORECASE)


def version_key(version: str) -> tuple[int, ...]:
    """Numeric sort key for a dotted version (non-numeric suffixes ignored)."""
    parts = []
    for piece in str(version).split("."):
        match = re.match(r"\d+", piece)
        parts.append(int(match.group()) if match else 0)
    return tuple(parts)


def requirement_line(floor: str) -> str:
    """Pinned requirement for ``floor``: ceiling on the next minor for 0.x, next major after."""
    key = version_key(floor)
    major = key[0] if key else 0
    minor = key[1] if len(key) > 1 else 0
    ceiling = f"0.{minor + 1}" if major == 0 else str(major + 1)
    return f"{PACKAGE}[{EXTRAS}]>={floor},<{ceiling}"


def floor_and_ceiling(requirement: str) -> tuple[str, str]:
    match = _FLOOR_RE.search(requirement)
    if not match:
        raise ValueError(f"unsupported qvantum-client requirement: {requirement!r}")
    return match.group(1), match.group(2)


def _manifest_path(root: Path | None = None) -> Path:
    return (root or REPO_ROOT) / "custom_components" / "qvantum" / "manifest.json"


def _requirement_paths(root: Path | None = None) -> tuple[Path, Path]:
    base = root or REPO_ROOT
    return base / "requirements.txt", base / "requirements-test.txt"


def _client_requirement(text: str, origin: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith(PACKAGE)]
    if len(lines) != 1 or not _PACKAGE_RE.match(lines[0]):
        raise ValueError(f"{origin}: expected exactly one qvantum-client requirement, got {lines!r}")
    return lines[0]


def read_pins(root: Path | None = None) -> str:
    """Return the shared requirement string, raising if the three files disagree."""
    manifest_text = _manifest_path(root).read_text(encoding="utf-8")
    entries = json.loads(manifest_text).get("requirements", [])
    client_entries = [entry for entry in entries if entry.startswith(PACKAGE)]
    if len(client_entries) != 1:
        raise ValueError(f"manifest.json: expected one qvantum-client requirement, got {client_entries!r}")
    manifest_req = client_entries[0]
    if not _PACKAGE_RE.match(manifest_req):
        raise ValueError(f"manifest.json: unsupported requirement {manifest_req!r}")
    req_path, test_path = _requirement_paths(root)
    requirement = _client_requirement(req_path.read_text(encoding="utf-8"), "requirements.txt")
    test_requirement = _client_requirement(test_path.read_text(encoding="utf-8"), "requirements-test.txt")
    if not (manifest_req == requirement == test_requirement):
        raise ValueError(
            "qvantum-client pins disagree: "
            f"manifest={manifest_req!r} requirements.txt={requirement!r} "
            f"requirements-test.txt={test_requirement!r}"
        )
    return manifest_req


def brief(text: str, limit: int = 40) -> str:
    """Truncate for the PR title."""
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def apply_update(new_requirement: str, root: Path | None = None) -> None:
    """Rewrite the pin in all three files."""
    manifest_path = _manifest_path(root)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["requirements"] = [
        new_requirement if entry.startswith(PACKAGE) else entry
        for entry in data.get("requirements", [])
    ]
    manifest_path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")

    for path in _requirement_paths(root):
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(PACKAGE):
                lines.append(new_requirement)
            else:
                lines.append(line)
        path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def versions_between(floor: str, latest: str, releases: list[str]) -> list[str]:
    """Published versions strictly above ``floor`` and at most ``latest``, oldest first."""
    low = version_key(floor)
    high = version_key(latest)
    picked = {
        version
        for version in releases
        if low < version_key(version) <= high and re.match(r"^\d", version)
    }
    return sorted(picked, key=version_key)


def note_bullets(body: str) -> list[str]:
    """Extract the bullet lines of a client GitHub Release body (headings dropped)."""
    bullets = []
    for line in body.splitlines():
        match = _BULLET_RE.match(line)
        if match:
            text = match.group(1).strip()
            if text:
                bullets.append(text)
    return bullets


def classify(notes: dict[str, str]) -> str:
    """Pick the bump PR's conventional prefix from the client release notes.

    ``feat`` when any included release carries a feature/perf entry, else ``fix``
    when it carries a fix, else ``chore`` — the same bucket the release changelog
    would give a PR of that prefix, so the client changes surface in the
    integration's release notes.
    """
    saw_fix = False
    for body in notes.values():
        for line in body.splitlines():
            if _NOTE_CHANGE_RE.match(line) or _NOTE_FEATURE_HEADING_RE.match(line):
                return "feat"
            if _NOTE_FIX_RE.match(line) or _NOTE_FIX_HEADING_RE.match(line):
                saw_fix = True
    return "fix" if saw_fix else "chore"


def build_pr_body(
    old_requirement: str,
    new_requirement: str,
    latest: str,
    notes: dict[str, str],
) -> str:
    """PR body whose ``## Summary`` carries the client's release-note bullets."""
    floor, _ = floor_and_ceiling(old_requirement)
    lines = [
        "## Summary",
        f"- Bump `{PACKAGE}` from {floor} to {latest} (`{new_requirement}`) in "
        "`custom_components/qvantum/manifest.json`, `requirements.txt` and `requirements-test.txt`.",
    ]
    for version, body in notes.items():
        bullets = note_bullets(body)
        if bullets:
            lines.append(f"- `{PACKAGE}` {version} changes:")
            lines.extend(f"  - {bullet}" for bullet in bullets)
        else:
            lines.append(f"- `{PACKAGE}` {version}: no GitHub Release notes found.")
    lines.extend(
        [
            "",
            "## Test plan",
            "- [ ] CI: `pytest`, coverage floor 92 %, `ruff` clean",
        ]
    )
    return "\n".join(lines) + "\n"


# --- Side effects (isolated for tests) ---------------------------------------


def fetch_latest_version(package: str = PACKAGE) -> str:
    url = f"https://pypi.org/pypi/{package}/json"
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)["info"]["version"]


def fetch_published_versions(package: str = PACKAGE) -> list[str]:
    url = f"https://pypi.org/pypi/{package}/json"
    with urllib.request.urlopen(url, timeout=30) as response:
        return list(json.load(response).get("releases", {}).keys())


def fetch_release_body(version: str, repo: str = CLIENT_REPO) -> str:
    """The client's GitHub Release notes for ``version``, or an empty string."""
    for prefix in TAG_PREFIXES:
        tag = f"{prefix}{version}"
        try:
            result = subprocess.run(
                ["gh", "release", "view", tag, "--repo", repo, "--json", "body", "--jq", ".body"],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            continue
        return result.stdout.strip()
    return ""


def _write_github_output(path: str | None, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", help="Target version (default: latest on PyPI)")
    parser.add_argument("--body-out", help="Write the PR body markdown to this path")
    parser.add_argument("--github-output", help="Append step outputs to this GitHub output file")
    args = parser.parse_args(argv)

    requirement = read_pins()
    floor, _ = floor_and_ceiling(requirement)
    latest = args.version or fetch_latest_version()
    if version_key(latest) <= version_key(floor):
        print(f"qvantum-client {floor} is current (latest {latest}); nothing to bump")
        _write_github_output(args.github_output, {"changed": "false"})
        return 0

    new_requirement = requirement_line(latest)
    versions = versions_between(floor, latest, fetch_published_versions()) or [latest]
    notes = {version: fetch_release_body(version) for version in versions}
    apply_update(new_requirement)

    body = build_pr_body(requirement, new_requirement, latest, notes)
    if args.body_out:
        Path(args.body_out).write_text(body, encoding="utf-8")

    kind = classify(notes)
    title = f"{kind}(client): bump qvantum-client to {latest}"
    _write_github_output(
        args.github_output,
        {
            "changed": "true",
            "version": latest,
            "branch": f"chore/bump-qvantum-client-{latest}",
            "title": title,
        },
    )
    print(f"planned {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
