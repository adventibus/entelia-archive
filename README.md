# framework

`command_framework`: the engine, a durable process runtime for semi-agentic systems. Agents are
checkpointed state machines; a root agent is a run; agents depend on each other only by spawning
and joining; models are agents too. Design: [../docs/framework-design.md](../docs/framework-design.md).

| Piece | Where |
|---|---|
| The record, the lease, a step's outcome (data only) | `process.py` |
| The pure lifecycle rules: transitions, faults, signals, answers, waits, intents | `transitions.py` |
| `Agent`, `@state`, `Spawn`, `Wait`, `Done` | `agent.py` |
| `AgenticAgent` (the model loop as states), the `Model` port, `core:decider` | `agentic.py` |
| The `StateStore` contract (fencing, atomic commits, history, events); memory and SQLite | `store.py`, `stores/` |
| The workspace port (`LocalFiles`, per-root scoping), `SessionFiles` over the `files` tool | `workspace.py`, `adapters/session_files.py` |
| The catalog (features -> agent declarations and classes) | `catalog.py`, `runtime/spec.py` |
| `ctx`, the executor loop, the engine's interface (spawn, signal, answer, events, run) | `context.py`, `executor.py`, `engine.py` |
| Views rebuilt from the records (the session layout tools read) | `views.py` |
| Grid references masked on every model turn | `grid_mask.py` |
| Tool transport (MCP over HTTP), output contracts, in-memory tools for tests | `adapters/`, `testing.py` |

Rules for working here: [AGENTS.md](AGENTS.md).

```bash
../.venv/bin/python -m pytest -q tests        # from this folder
```
