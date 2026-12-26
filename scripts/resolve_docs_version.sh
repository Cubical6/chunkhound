#!/usr/bin/env bash
# Run with bash from a Git checkout to append the docs version to GITHUB_ENV.
# Exits 0 on success or 1 if resolution or export fails.

set -euo pipefail

if [[ -z "${GITHUB_ENV:-}" ]]; then
  echo "GITHUB_ENV must be set for docs version export" >&2
  exit 1
fi

script_path="${BASH_SOURCE[0]//\\//}"
if ! script_dir="$(dirname -- "$script_path")"; then
  echo "Unable to resolve docs version: could not locate the resolver helper" >&2
  exit 1
fi

version="$(uv run --no-project --script "$script_dir/fork_docs_version.py")" || {
  echo "Unable to resolve docs version: uv run: exit $?" >&2
  exit 1
}

if [[ -z "$version" ]]; then
  echo "Unable to resolve docs version: derived version is empty" >&2
  exit 1
fi

printf 'CHUNKHOUND_DOCS_VERSION=%s\n' "$version" >> "$GITHUB_ENV"
