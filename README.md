# entelia

Durable agents on one engine. Agents are checkpointed state machines: every step commits
atomically, so a run survives crashes, restarts and deploys. Committed steps are never lost, and
an unfinished state runs again. Agents spawn and join children, ask people questions and receive
signals. Everything they do to the outside world goes through **effects**: the engine journals
each call and decides, from the effect's declared policy, whether a repeat may be sent.

**One engine, one app, one protocol.**

- **The engine** (`entelia-engine`, Rust) owns all state: runs, agent records, the effect
  journal, workspaces and grants. It schedules states, signs invocation tokens and recovers after
  crashes. It runs no agent code. There are two builds of one binary: `standalone` (SQLite and a
  local folder, one file, no configuration) and `server` (also PostgreSQL and S3).
- **Workers** run agent states and serve effects, in **Python, TypeScript or Rust**, through one
  [protocol](docs/protocol.md). The control plane goes through the engine. On the data plane,
  agent workers call effect workers directly (HTTP, or IPC on one host) with tokens the engine
  signed. Results are objects in storage, by reference.
- **The app** ([entelia-app](https://github.com/kimGreg/entelia-app)) is the UI, in its own
  repository: a desktop application that also runs the engine and workers on your machine, or a
  server pod beside the engine. It uses only the management API (`/api`): runs, questions,
  invocations to resolve, the registry, workers, workspaces, processes and tokens. The engine
  serves no UI; `/` answers where the API is.

The guarantee covers the agents (pure state). An effect is exactly as safe as its policy:
`read_only`, `idempotent`, `deduplicated` or `non_repeatable`. A non-repeatable call is sent at
most once; when its outcome is unknown, its step is blocked until an operator settles it. See
[docs/guarantees.md](docs/guarantees.md).

## Quick start

```bash
pip install entelia          # the Python SDK and CLI
entelia engine install       # the engine binary (or: cargo build -p entelia-engine)
python examples/quickstart.py
```

```python
from entelia import Agent, Done, Runtime, Spawn, Wait, effect, state


@effect("math:add", policy="read_only", version="1.0.0")
async def add(a: float, b: float) -> float:
    return a + b


class Add(Agent):
    name = "quickstart:add"
    version = "1.0.0"
    requires = {"math:add": "^1"}  # the effects this agent may call
    start = "add"

    @state
    async def add(self, ctx, data):
        return Done(await ctx.effect("math:add", a=ctx.input["a"], b=ctx.input["b"]))


class Total(Agent):
    name = "quickstart:total"
    version = "1.0.0"
    spawns = ["quickstart:add"]
    start = "split"

    @state
    async def split(self, ctx, data):
        return Spawn(
            {
                "left": ("quickstart:add", {"a": 1, "b": 2}),
                "right": ("quickstart:add", {"a": 3, "b": 4}),
            },
            then="join",
        )

    @state
    async def join(self, ctx, data):
        return Wait(join=["left", "right"], then="ask")

    @state
    async def ask(self, ctx, data):
        data["sum"] = sum(c["result"] for c in await ctx.children())
        return Wait(
            answer={"name": "scale", "question": "Multiply by?", "schema": {"type": "integer"}},
            then="finish",
        )

    @state
    async def finish(self, ctx, data):
        return Done({"total": data["sum"] * ctx.woke["answer"]})


async with Runtime(".entelia", agents=[Add, Total], effects=[add]) as rt:  # engine + worker
    run = await rt.start("quickstart:total")
    ...
```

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
entelia worker --url http://127.0.0.1:8080 --agents mypkg.agents --effects mypkg.effects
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
[Kernel semantics](docs/design.md) · [Stability](docs/stability.md)

## Development

```bash
cargo build -p entelia-engine                     # the standalone engine (target/debug)
cargo build -p entelia-engine --features server --target-dir target/server
uv venv && uv pip install -e "./sdk/python[dev]"
.venv/bin/python -m pytest -q                     # engine conformance, SDK, extensions, cross-language
cargo test --workspace                            # kernel, stores, engine, Rust SDK
(cd sdk/typescript && node --test test/*.test.ts)
```

The server tests need Docker with `postgres:16-alpine` and `chrislusf/seaweedfs:4.55`. The
UI and its browser tests live in entelia-app. The Helm install test needs kind and the locally built images. Each is skipped
without its requirements.
