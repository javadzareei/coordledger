# Contributing to coordledger

Thank you for your interest in contributing to `coordledger`.

## Guiding principles

- **No runtime dependencies**: `coordledger` runs on Python 3.11+ using only the standard
  library. The one exception is `tzdata` on Windows, which has no timezone database of its own. Do not
  add other third-party packages to `[project].dependencies` in `pyproject.toml`.
- **Fail closed**: whenever input is missing, ambiguous, stale, or malformed, validation and the
  execution gate must fail rather than assume safety.
- **English only**: all code, comments, docstrings, documentation, tests, commit messages, and
  pull requests must be written in English.
- **Typed and tested**: every public function needs type hints, a docstring, and unit tests.

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Run the examples and most tests with an IANA timezone database installed. The local claim workflow
requires a POSIX filesystem that supports file locking.

## Running checks locally

Run the linter and test suite before opening a pull request:

```bash
ruff check .
python -m pytest -q
```

To verify packaging cleanly:

```bash
python -m pip install build twine
python -m build
twine check --strict dist/*
```

## Pull request checklist

- [ ] Code changes stay within Python 3.11+ standard library at runtime.
- [ ] New or updated behavior has unit and/or CLI tests (including negative/fail-closed cases).
- [ ] `ruff check .` passes with zero warnings.
- [ ] `python -m pytest -q` passes with zero failures.
- [ ] Documentation (`README.md`, `docs/PROTOCOL.md`, `docs/DESIGN.md`) is updated if CLI flags,
      config options, or schema fields changed.

## Changelog line

Please do not edit `CHANGELOG.md` in a pull request. Instead, fill in the
"Changelog line" section of the pull request description with one sentence
for users, or `none` for tests, CI and docs-only changes. The maintainer adds
these lines to `CHANGELOG.md` at release time, so pull requests merged on the
same day never conflict there.

## Recognition

Every merged pull request is credited in [CONTRIBUTORS.md](CONTRIBUTORS.md) and
in the release notes, and issue reports, reviews and discussion count as
contributions too. [GOVERNANCE.md](GOVERNANCE.md#recognition) has the details.

## Code of Conduct

Everyone who takes part in this project is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
