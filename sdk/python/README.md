# entelia (Python SDK)

The Python SDK and CLI for [entelia](https://github.com/kimGreg/entelia): durable agents and
effects on one engine. Agents are checkpointed state machines whose every step commits atomically;
everything they do to the outside world goes through effects, which the engine journals and
retries only as their declared policy allows.

This package contains the SDK (agents, effects, workers, the client), the `entelia` command, the
standard extensions (`effect-llm`, `effect-mcp`, `effect-workspace`, `effect-sandbox`,
`agent-llm`) and `Runtime`, which runs an engine and a worker on one machine. The engine itself is
a separate Rust binary.

```bash
pip install entelia          # the SDK and CLI
entelia engine install       # the engine binary
```

```python
from entelia import Agent, Done, Runtime, effect, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    return a + b


class Add(Agent):
    name = "quickstart:add"
    version = "1.0.0"
    requires = {"math:add": "^1"}
    start = "add"

    @state
    async def add(self, ctx, data):
        return Done(await ctx.effect("math:add", a=ctx.input["a"], b=ctx.input["b"]))


async with Runtime(".entelia", agents=[Add], effects=[add]) as rt:  # engine + worker
    run = await rt.start("quickstart:add", {"a": 1, "b": 2})
```

Documentation: [the SDK guide](https://github.com/kimGreg/entelia/blob/main/docs/sdk.md),
[the protocol](https://github.com/kimGreg/entelia/blob/main/docs/protocol.md) and
[the guarantees](https://github.com/kimGreg/entelia/blob/main/docs/guarantees.md).
