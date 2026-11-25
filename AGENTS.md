# Rules for this unit (framework layer)

The engine, nothing more: light and stable. See ../docs/layers.md (section 1).

- Owns workflow and agent specs, the graph runner, the agent context, the artifact envelope,
  the tool transport and session store adapters, and the agentic loop (`loop/`, extra `loop`).
- Names no domain: no feature, doctrine, map or report term, no Hangul in source
  (`tests/test_isolation.py::test_the_framework_names_no_domain`).
- Imports none of our other packages. Reaches tools only over MCP (or the transport the stack
  passes in). Keeps files only through the `files` tool (`adapters.FilesStore`).
- No UI, no database, no deployment files.
- Tests here use fakes; they never need the platform or a server.
