#!/bin/sh
# Build the one wheel and install it in fresh environments: alone (the core needs no extra) and
# with each extra alone; then import that part and load what it registers (roadmap R1).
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
check "" "import entelia; from entelia.testing import memory_runtime; memory_runtime()"
check agent-llm "import entelia.agents.llm as a; from entelia.testing import memory_runtime as m; a.register(m().registrar)"
check effect-mcp "import entelia.providers.effect.mcp"
check console "import entelia.console; from entelia.testing import memory_runtime as m; entelia.console.console_app(m())"
check effect-opensandbox "from entelia.runtime.plugins import load; from entelia.testing import memory_runtime as m; load('effect-opensandbox')(m().registrar)"
check store-postgres "from entelia.runtime.plugins import store_factory; store_factory('postgres')"
check workspace-s3 "from entelia.runtime.plugins import workspace_factory; workspace_factory('s3')"
check agent-coding "import entelia.agents.coding"
