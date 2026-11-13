#!/usr/bin/env bash
# CI local: reproduce .github/workflows/ci.yml en venvs temporales.
#   core  = pip install -e ".[dev]"              (solo stdlib)
#   accel = lo anterior + scipy pyproj zstandard (rama scipy de graph.py)
# Uso: scripts/ci.sh   (PYTHON=python3.12 para fijar el intérprete base)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

run_matrix() {
  local name="$1"
  shift
  local venv="$WORK/$name"
  echo "== matriz $name =="
  "$PYTHON" -m venv "$venv"
  "$venv/bin/python" -m pip install --quiet --upgrade pip
  "$venv/bin/python" -m pip install --quiet -e "$ROOT[dev]"
  if [ "$#" -gt 0 ]; then
    "$venv/bin/python" -m pip install --quiet "$@"
  fi
  (cd "$ROOT" && "$venv/bin/python" -m pytest -q)
}

run_matrix core
run_matrix accel scipy pyproj zstandard
echo "OK: matrices core y accel verdes"
