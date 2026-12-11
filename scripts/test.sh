#!/bin/sh
# Quality gate: ruff (0) + mypy (0) + pytest, no external services required.
set -eu
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
"$PY" -m ruff check --force-exclude app tests scripts
"$PY" -m mypy app tests
"$PY" -m pytest -q "$@"
