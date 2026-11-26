# Rules for this unit (framework layer)

The engine, nothing more: light and stable. See ../docs/layers.md (section 1).

- Owns the engine: records and their pure lifecycle rules, agents as state machines, the
  state store contract and its adapters, the executor, `ctx`, the agentic loop (no ADK), views,
  the artifact envelope and the tool transport.
- Names no domain: no feature, doctrine, map or report term, no Hangul in source
  (`tests/test_isolation.py::test_the_framework_names_no_domain`).
- Imports none of our other packages. Reaches tools only over MCP (or the transport the stack
  passes in). Keeps files through its workspace port (a local folder, or the `files` tool).
- No UI, no database, no deployment files.
- Tests here use fakes; they never need the platform or a server.
