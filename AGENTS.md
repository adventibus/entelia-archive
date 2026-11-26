# Rules for this repository

statecraft is the engine, nothing more: light and stable. Its design is docs/design.md.

- Owns the engine: records and their pure lifecycle rules, agents as state machines, the state
  store contract and its adapters, the executor, `ctx`, the agentic loop (no ADK), views, the
  artifact envelope and the tool transport.
- Names no application domain and imports no application package (`tests/test_standalone.py`).
- Imports only the standard library and its declared dependencies.
- No UI, no deployment files.
- Tests use fakes; they never need a server or a model key.
