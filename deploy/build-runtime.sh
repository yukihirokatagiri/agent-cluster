#!/usr/bin/env bash
# Build on Linux for nodes with the same architecture and compatible glibc.
set -euo pipefail
out=$(realpath -m "${1:?supply an output directory}")
mkdir -p "$out"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
uv python install "$(cat .python-version)" --install-dir "$stage/interpreters" --no-bin
python_exe=$(find "$stage/interpreters" -path '*/bin/python3.12' -type f -print -quit)
test -x "$python_exe"
mkdir -p "$stage/runtime"
mv "$(dirname "$(dirname "$python_exe")")" "$stage/runtime/python"
uv export --locked --extra controller --no-dev --no-emit-project --format requirements-txt -o "$stage/requirements.txt" >/dev/null
uv pip install --python "$stage/runtime/python/bin/python3" --target "$stage/runtime/packages" --require-hashes -r "$stage/requirements.txt"
uv build --wheel --out-dir "$stage/wheels"
uv pip install --python "$stage/runtime/python/bin/python3" --target "$stage/runtime/packages" --no-index --no-deps "$stage"/wheels/*.whl
PYTHONPATH="$stage/runtime/packages" "$stage/runtime/python/bin/python3" -c 'import agentcluster.agent, agentcluster.controller, psycopg'
tar -czf "$out/runtime.tar.gz" -C "$stage/runtime" python packages
