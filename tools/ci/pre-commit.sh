#!/usr/bin/env bash
# MediaHub pre-commit hook (invoked via git core.hooksPath).
set -euo pipefail
root=$(git rev-parse --show-toplevel)
cd "$root"

mapfile -t py_files < <(git -c core.quotePath=false diff --cached --name-only --diff-filter=ACMR -- '*.py')
mapfile -t sh_files < <(git -c core.quotePath=false diff --cached --name-only --diff-filter=ACMR -- '*.sh')

if [ "${#py_files[@]}" -gt 0 ]; then
  if [ -x ".venv/Scripts/ruff.exe" ]; then
    .venv/Scripts/ruff.exe check "${py_files[@]}"
  elif command -v ruff >/dev/null 2>&1; then
    ruff check "${py_files[@]}"
  elif command -v uvx >/dev/null 2>&1; then
    uvx ruff check "${py_files[@]}"
  else
    echo "pre-commit: warning: ruff not found (.venv/Scripts/ruff.exe, ruff, or uvx); skipping Python lint." >&2
  fi
fi

if [ "${#sh_files[@]}" -gt 0 ]; then
  for f in "${sh_files[@]}"; do
    bash -n "$f"
  done
fi
