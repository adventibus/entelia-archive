# entelia

Durable agents on one engine. An agent is a graph of states: each state declares what it may do,
and its code decides, one transition at a time. Every transition commits atomically, so a run
survives crashes, restarts and deploys: committed work is never lost, and a state that did not
commit runs again on the same snapshot. Agents start effects, timers and child agents as
**promises**, join them by rule (all, any, first, quorum), receive messages and signals. The
execution model is specified in TLA+ and checked by TLC ([formal/](formal/README.md)).

**One engine, one app, one protocol.**

- **The engine** (`entelia-engine`, Rust) owns all state: runs, agents, promises, the effect
  journal, workspaces and grants. It validates and commits every transition, schedules states and
  effects, and recovers after crashes. It runs no agent code. There are two builds of one binary:
  `standalone` (SQLite and a local folder, one file, no configuration) and `server` (also
  PostgreSQL and S3).
- **Workers** run agent states and serve effects, in **Python, TypeScript or Rust**, through one
  [protocol](docs/protocol.md). Workers pull their tasks; results are objects in storage, passed
  by reference, never through the engine.
- **The app** ([entelia-app](https://github.com/kimGreg/entelia-app)) is the UI, in its own
  repository: a desktop application that also runs the engine and workers on your machine, or a
  server pod beside the engine. It uses only the management API (`/api`). The engine serves no
  UI; `/` answers where the API is.

The guarantee covers the agents. An effect is exactly as safe as its policy: `read_only`,
`idempotent`, `deduplicated` or `non_repeatable`. A non-repeatable call is never sent twice: when
its worker is lost, its outcome is **unknown**, which the agent sees and decides on, or which the
effect's provider reconciles, or an operator decides. See [docs/guarantees.md](docs/guarantees.md).

## Quick start

```bash
pip install entelia          # the Python SDK and CLI
entelia engine install       # the engine binary (or: cargo build -p entelia-engine)
python examples/quickstart.py
```

```python
from entelia import FINISH, Agent, All, Runtime, agent_ref, effect, effect_ref, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    return a + b


class Add(Agent):
    name = "quickstart:add"
    version = "1.0.0"
    plus = effect_ref("math:add", "^1")  # what this agent may call

    @state(start=True, to=["done"], uses={plus: 1})  # what this state may do
    def add(self, ctx):  # what it does
        return ctx.emit(self.plus(a=ctx.input["a"], b=ctx.input["b"]), label="sum", to="done")

    @state(to=[FINISH])
    def done(self, ctx):
        s = ctx.promises("sum")
        return ctx.finish(s[0].value) if s.all_resolved else ctx.pending()


class Total(Agent):
    name = "quickstart:total"
    version = "1.0.0"
    adder = agent_ref("quickstart:add", "^1")
    ask = effect_ref("human:ask", "^1")  # a question to a person is an effect

    @state(start=True, to=["gather"], uses={adder: 2})
    def split(self, ctx):
        return ctx.spawn([self.adder(a=1, b=2), self.adder(a=3, b=4)], label="parts", to="gather")

    @state(to=["scale"])
    def gather(self, ctx):
        return ctx.join(All("parts"), to="scale") if ctx.joinable(All("parts")) else ctx.pending()

    @state(to=["multiply"], uses={ask: 1})
    def scale(self, ctx):
        ctx.data["sum"] = sum(r.value for r in ctx.results("parts"))
        return ctx.emit(self.ask(question="Multiply by?", schema={"type": "integer"}), label="factor", to="multiply")

    @state(to=[FINISH])
    def multiply(self, ctx):
        f = ctx.promises("factor")
        return ctx.finish({"total": ctx.data["sum"] * f[0].value}) if f.all_resolved else ctx.pending()


async with Runtime(".entelia", agents=[Add, Total], effects=[add]) as rt:  # engine + worker
    run = await rt.start("quickstart:total")
    ...
```

More in [`examples/`](examples): a fan-out pipeline with a quorum, deadlines and retries; a
supervisor of nested children; an agentic assistant with tools, turn timers and late results;
recovery from faults, lost workers and engine restarts; one run across three languages.

## Demos (0.0.3)

Recorded in the console of a standalone deployment (0.0.3; demos now come from entelia-app):

- [Quickstart](https://github.com/kimGreg/entelia/releases/download/v0.0.3/entelia-quickstart.mp4): a run that spawns, joins, asks a person and finishes; the effect journal, the registry, workers and processes.
- [One run, three languages](https://github.com/kimGreg/entelia/releases/download/v0.0.3/entelia-survey-three-languages.mp4): Python, TypeScript and Rust workers; the Rust worker dies mid-state, the Runtime Manager restarts it, the run completes.
- [An LLM agent](https://github.com/kimGreg/entelia/releases/download/v0.0.3/entelia-llm-agent.mp4): `LlmAgent` on openai/gpt-oss-20b calling effects as tools, every turn and call journaled.

## Running it

| | How |
|---|---|
| one machine, one process | `Runtime(folder, agents=..., effects=...)`: starts a standalone engine and serves your agents from your process |
| one machine, several processes | `entelia runtime --config runtime.yaml`: the Runtime Manager supervises the engine and workers (headless; on a desktop, the entelia app does this) |
| servers | the `server` engine on PostgreSQL and S3 with workers anywhere: [Compose](deploy/compose), [Helm](deploy/helm/entelia) |

```bash
entelia-engine serve --port 8080 --data-dir .entelia     # the standalone engine; API at /api
entelia --url http://127.0.0.1:8080 worker --agents mypkg.agents --effects mypkg.effects
entelia run quickstart:total --wait
```

## SDKs and extensions

| | |
|---|---|
| Python | `pip install entelia`: [docs/sdk.md](docs/sdk.md) |
| TypeScript | [`sdk/typescript`](sdk/typescript): Node 23.6+, no dependencies |
| Rust | [`sdk/rust`](sdk/rust): the `entelia-sdk` crate |
| standard effects | `llm:generate` (any OpenAI-compatible endpoint), MCP servers' tools, `workspace:*`, `sandbox:exec`: [docs/extensions.md](docs/extensions.md) |
| standard agents | `LlmAgent`, a model that works by calling effects as tools |

[`examples/survey`](examples/survey) runs one job across all three languages. A Rust worker is
killed in the middle of a state and the step moves to a restarted one.

## Documentation

[Protocol](docs/protocol.md) · [Architecture](docs/architecture.md) ·
[Guarantees](docs/guarantees.md) · [SDKs](docs/sdk.md) · [Extensions](docs/extensions.md) ·
[App](docs/console.md) · [Providers](docs/providers.md) · [Deploying](deploy/README.md) ·
[Execution semantics](formal/README.md) · [Plan for 0.0.5](docs/plans/0.0.5.md) · [Stability](docs/stability.md)

## Development

```bash
cargo build -p entelia-engine                     # the standalone engine (target/debug)
cargo build -p entelia-engine --features server --target-dir target/server
uv venv && uv pip install -e "./sdk/python[dev]"
.venv/bin/python -m pytest -q                     # HTTP API, SDK, extensions, demos, cross-language
cargo test --workspace                            # kernel and engine conformance, service, stores, Rust SDK
make -C formal all                                # the TLA+ models (TLC; long)
(cd sdk/typescript && npm test)
```

The server tests need Docker with `postgres:16-alpine` and `chrislusf/seaweedfs:4.55`. The
UI and its browser tests live in entelia-app. The Helm install test needs kind and the locally built images. Each is skipped
without its requirements.
