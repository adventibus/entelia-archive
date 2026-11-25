# framework

`command_framework`: The engine: workflow and agent specs, graph runner, agent context, artifact envelope, tool transport (MCP over HTTP), session store (the `files` tool), agentic loop.

Contract: `agent.yaml` / workflow YAML schemas (`graph/spec.py`), `NodeContext`, `Artifact`, the `Tools` and `Store` protocols.

Rules for working here: [AGENTS.md](AGENTS.md).

```bash
make test-unit UNIT=framework            # its tests, from this folder
```
