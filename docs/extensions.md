# Extensions

Standard effects and agents, in the Python package (extras name what they need).

| | Effects | Policy | Notes |
|---|---|---|---|
| `entelia.effects.llm` (`effect-llm`) | `llm:generate` | idempotent | any OpenAI-compatible endpoint: `ENTELIA_LLM_BASE_URL` (default OpenRouter, which is asked for zero retention), `ENTELIA_LLM_MODEL`, `ENTELIA_LLM_API_KEY`; classified failures (context overflow, refused, unavailable); `FakeModel` for tests |
| `entelia.effects.mcp` (`effect-mcp`) | `<server>:<tool>` | `non_repeatable` unless configured | MCP servers over stdio, HTTP or in memory; `policy`, `policies` per tool, or `trust_annotations`; the invocation key goes in `_meta`; `entelia worker --mcp servers.yaml` |
| `entelia.effects.workspace` (`effect-workspace`) | `workspace:read`, `list`, `write`, `edit`, `delete` | read_only / idempotent | files in the run's workspace (local or S3); `edit` replaces one exact occurrence and is idempotent |
| `entelia.effects.sandbox` (`effect-sandbox`) | `sandbox:exec` | deduplicated | a shell command in the run's workspace, once per key (receipts in `.entelia/receipts`); `ENTELIA_SANDBOX=local|docker` |

```bash
entelia worker --url http://127.0.0.1:8080 --effects entelia.effects.llm --effects entelia.effects.workspace
```

## `LlmAgent` (`agent-llm`)

A model that works by calling effects as tools. Each model turn is a durable step (`think`), and
so is each round of tool calls (`act`). Tool calls keep their keys across retries, so a committed
reply or tool result is never asked for again.

```python
from entelia.agents.llm import LlmAgent


class Researcher(LlmAgent):
    name = "research:assistant"
    version = "1.0.0"
    tools = ["search:query", "workspace:write"]  # required effects, offered as tools
    instructions = "Research the topic and write notes/summary.md."
    skills = {"style": "Short sentences."}
    max_turns = 12
```

Input `{"task": ..., "messages"?: [...]}`; result `{"answer", "turns", "usage"}`. Tool schemas
come from the engine's specs of the pinned effects.
