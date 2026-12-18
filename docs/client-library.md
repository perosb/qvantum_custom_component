# The qvantum-client library

The heat-pump communication code — cloud HTTP and local Modbus TCP — is a
standalone Python library, `qvantum-client`, living in this repository under
`lib/`. The Home Assistant integration consumes a vendored copy of it, because
the HACS zip is built from `custom_components/qvantum/` alone and must not
require a pip install at setup time.

## Where the code lives

| Path | Role |
|---|---|
| `lib/src/qvantum_client/` | **source of truth** — distribution `qvantum-client`, import `qvantum_client` |
| `lib/tests/` | the library's own tests, run without Home Assistant installed |
| `lib/pyproject.toml`, `lib/README.md`, `lib/LICENSE` | packaging, public usage docs, MIT license |
| `custom_components/qvantum/client/` | **generated** vendored copy used by HA (`from .client.cloud import ...`) |
| `scripts/sync_vendored_client.py` | copies the source over the copy, or checks parity with `--check` |
| `tests/test_client_vendor_parity.py` | fails CI on drift, an unexpected module in the copy, or a top-level `import qvantum_client` in HA code |

The 13 modules are the same in both trees. Internal imports are relative, so the
same files work unchanged as `qvantum_client.*` (installed) and as
`custom_components.qvantum.client.*` (vendored); the sync script rewrites
nothing.

## Changing the client

1. Edit `lib/src/qvantum_client/` (never `custom_components/qvantum/client/`).
2. Run `python scripts/sync_vendored_client.py --write`.
3. Commit both trees in the same PR.

`--check` is the same function the parity test calls; it compares sha256 per
file and refuses a vendored copy that contains a `*.py` not in
`VENDORED_FILES`.

## Dependencies

Base package: none (standard library only); `import qvantum_client` must not
pull `aiohttp` or `modbus_connection`. Each transport is an optional extra:
`qvantum-client[cloud]` (`aiohttp`) and `qvantum-client[modbus]`
(`modbus-connection>=4.10.0,<5.0.0`, the same pin as `manifest.json` and
`requirements.txt`). `lib/tests/test_no_ha.py` enforces all three rules — no
`homeassistant`/`custom_components` imports, no transport imported by the bare
package, and each transport importable without the other's dependency.

## Tests and coverage

The library tests live in `lib/tests/` and are run from `lib/` — its
`pyproject.toml` puts `src` on pytest's `sys.path`, so no editable install is
needed once the test dependencies are present (`pip install -r
lib/requirements-test.txt`); `pip install -e ./lib` is what makes
`import qvantum_client` work outside pytest:

```bash
cd lib && ../.venv/bin/python -m pytest tests
```

CI runs them in the `lib-test` job (`test.yml`) on Python 3.13 and 3.14, with no
Home Assistant installed. The `lib-build` job builds the sdist and wheel from
`lib/` on every PR, runs `twine check`, imports the wheel in a bare venv with
`--no-deps` and checks the wheel carries only the package — the same build the
publish workflow runs on a tag, exercised before there is a tag to cut. They deliberately omit the
`pytest_homeassistant_custom_component` plugin that `tests/conftest.py` loads,
and they carry their own copy of the `mock_session` fixture and `test_data/`.

The integration suite keeps only the assertions that read Home Assistant's own
lists — `REQUIRED_MODBUS_METRICS`, `BINARY_SENSOR_NAMES`,
`MODBUS_ONLY_BINARY_SENSORS` and the fetch universe — in
`tests/test_modbus_contract.py`, plus the vendored-tree guards in
`tests/test_client_package.py` and `tests/test_client_vendor_parity.py`.
`.coveragerc`'s `[run] omit` excludes `*/qvantum/client/*` (coverage does not read `pytest.ini`),
so the two coverage universes are separate: `qvantum_client` in `lib-test`
(`--cov=qvantum_client`, floor 78 in `lib/pyproject.toml`; measured 78.6 %) and
the integration's own modules in the `test` job (`--cov-fail-under=92`; 95.76 %
measured after the split). The library figure is lower than the integration's
because several cloud-client branches were only exercised indirectly by HA-side
tests (token lifecycle, elevate-access flow); the library suite is the place to
add direct tests for them. Duplicating the client tests across both suites would
let one suite's coverage hide a hole in the other.

## Versioning and release

The version lives in `qvantum_client/__init__.py` (`__version__`, read by
`pyproject.toml` through `dynamic`). It is independent of the integration's
version in `manifest.json`/`const.py`, which `release.yml` still owns
exclusively.

Publishing is `.github/workflows/publish-lib.yml`:

- Trigger: a **`lib-v*` tag** pushed to `main`, or a manual **Run workflow** with
  the tag as its input (for a retry). A `lib-v*` tag is deliberately not a GitHub
  release, so the integration's `release.yml` does not run for it and never
  touches `manifest.json`/`const.py` or the HACS zip.
- The workflow refuses any ref not reachable from `main`, asserts the tag equals
  `qvantum_client.__version__`, builds the sdist and wheel from `lib/`, runs
  `twine check`, imports the wheel in a bare venv with `--no-deps` (proving the
  base package still pulls neither `aiohttp` nor `modbus_connection`), and
  uploads with **trusted publishing** (OIDC `id-token: write` in the `pypi`
  environment — no long-lived token in the repository).
- One-time setup on PyPI, not a repo secret: add a pending trusted publisher for
  the project naming this repository, the workflow file `publish-lib.yml` and the
  environment `pypi`.

Release procedure: bump `__version__` in a normal PR, merge it, then tag the
merged commit (`git tag lib-v0.1.0 <sha> && git push origin lib-v0.1.0`). The
first publish creates the project on PyPI, so configure the pending publisher
before pushing the first tag. The integration keeps using its vendored copy
regardless; moving `manifest.json` to require `qvantum-client` from PyPI is a
separate, later change that deletes `custom_components/qvantum/client/`, the
sync script and the parity test together.
