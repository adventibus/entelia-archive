# entelia (Python SDK)

The Python SDK and CLI for [entelia](https://github.com/kimGreg/entelia): durable agents and
effects on one engine. Agents are graphs of states whose every transition commits atomically;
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
from entelia import FINISH, Agent, Runtime, effect, effect_ref, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    return a + b


class Add(Agent):
    name = "quickstart:add"
    version = "1.0.0"
    plus = effect_ref("math:add", "^1")  # what this agent may call

    @state(start=True, to=["done"], uses={plus: 1})  # what this state may do
    def add(self, ctx):  # what it does: one transition
        return ctx.emit(self.plus(a=ctx.input["a"], b=ctx.input["b"]), label="sum", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        s = ctx.promises("sum")
        return ctx.finish(s[0].value) if s.all_resolved else ctx.pending()


async with Runtime(".entelia", agents=[Add], effects=[add]) as rt:  # engine + worker
    run = await rt.start("quickstart:add", {"a": 1, "b": 2})
    print(await rt.result(run))
```

Documentation: [the SDK guide](https://github.com/kimGreg/entelia/blob/main/docs/sdk.md),
[the protocol](https://github.com/kimGreg/entelia/blob/main/docs/protocol.md) and
[the guarantees](https://github.com/kimGreg/entelia/blob/main/docs/guarantees.md).
