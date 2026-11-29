#!/bin/sh
# Build the one wheel and install it in fresh environments: alone (the SDK needs no extra) and
# with each extra alone; then import that part.
#   scripts/check_wheels.sh [OUT_DIR]
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$(mktemp -d)}
mkdir -p "$OUT/wheels"
uv build --wheel -q -o "$OUT/wheels" "$ROOT"
WHEEL=$(ls "$OUT"/wheels/entelia-[0-9]*.whl)
check() {  # extra ("" for none), then a line of Python to run
  env="$OUT/env-${1:-core}"
  uv venv -q --clear --python 3.12 "$env"
  if [ -n "$1" ]; then spec="entelia[$1] @ file://$WHEEL"; else spec="$WHEEL"; fi
  uv pip install -q --python "$env/bin/python" "$spec"
  "$env/bin/python" -c "$2"
  echo "ok $env"
}
check "" "import entelia, entelia.cli, entelia.testing; from entelia import Agent, Worker, Client, Runtime"
check effect-llm "import entelia.effects.llm"
check effect-mcp "import entelia.effects.mcp, mcp"
check effect-workspace "import entelia.effects.workspace"
check effect-sandbox "import entelia.effects.sandbox"
check agent-llm "import entelia.agents.llm"
