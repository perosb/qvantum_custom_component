# The qvantum-client package

The heat-pump communication code — cloud HTTP and local Modbus TCP — is a
standalone Python package, `qvantum-client` (import `qvantum_client`), developed
and released in its own repository:

- source, tests, CI and release docs: <https://github.com/perosb/qvantum-client>
- published package: <https://pypi.org/project/qvantum-client/>

This repository does not vendor it. The Home Assistant integration declares the
package in `manifest.json` and Home Assistant pip-installs it at setup, exactly
like `modbus-connection`. `0.1.0` and `0.1.1` were first published from this
repository during the extraction; publishing now lives in the package
repository.

## Dependency pin

The same requirement appears in three files and must stay in sync:

| File | Requirement |
|---|---|
| `custom_components/qvantum/manifest.json` (`requirements`) | `qvantum-client[cloud,modbus]>=<floor>,<ceiling>` (the manifest is the reference) |
| `requirements.txt` | same requirement |
| `requirements-test.txt` | same requirement (CI's integration suite and `run-tests.sh`) |

The extras carry the transport dependencies: `cloud` pulls `aiohttp`, `modbus`
pulls `modbus-connection>=4.10.0,<5.0.0` — the same pin as the manifest entry
for the Modbus transport. The base package has no third-party imports at all.

While the library is `0.x`, a **minor** bump (`0.1.x` → `0.2.0`) may contain a
breaking API change and needs the range here raised and the full integration
suite run; a **patch** (`0.1.1` → `0.1.2`) is compatible and is installed by the
existing range without a manifest edit (Home Assistant re-resolves requirements
when its installed set changes, so bump the floor to force an upgrade if a fix
must be picked up).

## Automatic dependency bumps

`.github/workflows/bump-client.yml` runs daily and on `workflow_dispatch` (with
an optional target version):

- It compares the newest PyPI version with the floor in the three pin files and
  is a no-op when the pin already covers it.
- When a newer release exists it raises the floor to that version (keeping the
  0.x ceiling rule above), commits `chore/bump-qvantum-client-<version>` and
  opens a pull request.
- The pull request's title carries the prefix the client's release notes
  warrant — `feat(client):` when any included release has a feature/perf entry,
  `fix(client):` for fixes only, `chore(client):` otherwise — so `pr-labels`
  maps it to `enhancement`/`bug`/`chore` and the per-release changelog puts the
  bump where its content belongs.
- Its `## Summary` quotes the client's GitHub Release notes (nested bullets per
  version between the old floor and the new one), so
  `generate_release_changelog.py` includes the client changes in the
  integration's release notes.

The pull request carries the `docs-not-needed` label automatically: raising a
dependency pin is not a behaviour change that needs prose, so the `docs` job
would otherwise fail it. `BUMP_TOKEN` passes `--label docs-not-needed` on
creation, and the `docs` job reads the PR's current labels from the GitHub API
at runtime instead of trusting the event payload (which can predate a label
added just after creation), so the opened `Test` run sees the label and no
second run from a later edit is needed.

Opening the pull request needs the repository secret **`BUMP_TOKEN`** — a
fine-grained personal access token scoped to this repository with **Contents**,
**Pull requests** and **Issues** read/write. A pull request opened with `GITHUB_TOKEN` does
not trigger the `Test` workflow, so CI would never run on it; the branch push
uses the workflow's own token. Manual pin bumps are still fine (keep the three
files equal), and the script can be run locally with
`python .github/scripts/bump_client.py --body-out /tmp/body.md`.

## Changing the client

- A client change (register map, endpoint, wire payload, protocol) is a change
  in `perosb/qvantum-client` — imports are `from qvantum_client.cloud import ...`
  / `from qvantum_client.modbus import ...`, never `homeassistant*` or
  `custom_components*`. Its suite runs without Home Assistant, has its own
  coverage floor and Python-version matrix, and tests the write helpers, cached
  read branches and access-grant flow directly.
- Release there first (version bump + `v*` tag — the historical `lib-v0.1.2` aside —
  trusted publishing, and the same release-notes format this repo uses: see
  that repository's README/AGENTS), then consume it here by raising the
  requirement range in the three files above in an ordinary PR.
- Several integration tests exercise client paths through the coordinators, but
  the client package is external to this repo's coverage universe
  (`.coveragerc` measures only `custom_components/qvantum`). Assertions that read
  Home Assistant's own lists — the fetch universe, `BINARY_SENSOR_NAMES`,
  `MODBUS_ONLY_BINARY_SENSORS` — stay here in `tests/test_modbus_contract.py`
  because the package does not own those lists.
