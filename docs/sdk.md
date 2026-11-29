# SDKs

Three SDKs speak the same [protocol](protocol.md) with the same model: **agents** (state machines
whose states return what happens next) and **effects** (functions with a policy, served on a data
plane). A worker may serve agents, effects, or both. Canonical JSON (sorted keys, no whitespace,
integral numbers without a fraction) gives the same argument digests in every language.

## Python (`pip install entelia`)

```python
from entelia import Agent, Done, EffectContext, EffectError, Spawn, Wait, Worker, effect, state


@effect("files:note", policy="idempotent", version="1.0.0", workspace="write")
def note(ctx: EffectContext, path: str, text: str) -> str:  # blocking functions run in a thread
    ctx.workspace.write(path, text)  # the run's workspace, by grant
    return path


class Writer(Agent):
    name = "demo:writer"
    version = "1.0.0"
    requires = {"files:note": "^1"}
    workspace = "write"
    start = "write"

    @state
    async def write(self, ctx, data):
        path = await ctx.effect("files:note", path="a.txt", text=ctx.input["text"])
        await ctx.publish("note", {"path": path})  # an artifact, at commit
        return Done(path)


await Worker("http://127.0.0.1:8080", agents=[Writer], effects=[note]).run()
```

| In a state | |
|---|---|
| `ctx.effect(name, key=?, call=?, **args)` | call an effect the agent requires |
| `ctx.publish(kind, payload)`, `ctx.read(kind, by=?)` | artifacts of the run |
| `ctx.children()` | name, id, status, view, result of each child |
| `ctx.woke`, `ctx.mailbox`, `ctx.signal(...)`, `ctx.note(...)` | the wake reason, messages, signals at commit |
| `ctx.input`, `ctx.state`, `ctx.step`, `ctx.run_id`, `ctx.agent_id`, `ctx.specs` | the task |
| returns | a state name, `Spawn({...}, then=)`, `Wait(join=/answer=/sleep=, then=)`, `Done` or `Done(result)` |

Also `Client`/`AsyncClient` (the management API), `Runtime` (an engine and a worker in one
process), `RuntimeManager` (`entelia runtime`), `entelia.engine` (find, install, launch the binary)
and `entelia.testing`. The CLI is `entelia worker|runtime|engine|run|runs|status|questions|answer|signal|agents|effects|workers|token`.

## TypeScript (`sdk/typescript`, Node 23.6+, no dependencies)

```ts
import { defineAgent, defineEffect, done, Worker } from "@entelia/sdk";

const measure = defineEffect({
  name: "survey:measure", version: "1.0.0", policy: "read_only",
  inputSchema: { type: "object", properties: { site: { type: "string" } }, required: ["site"] },
  handler: ({ site }) => ({ site, score: 42 }),
});
const inspect = defineAgent({
  name: "survey:inspect", version: "1.0.0", requires: { "survey:measure": "^1" },
  states: { async inspect(ctx) { return done(await ctx.effect("survey:measure", { site: ctx.input.site })); } },
});
await new Worker({ url: "http://127.0.0.1:8080", agents: [inspect], effects: [measure] }).run();
```

Outcomes are `next`, `spawn`, `join`, `ask`, `sleep` and `done(result)`; `Client` covers runs and
questions.

## Rust (`sdk/rust`, the `entelia-sdk` crate)

```rust
let record = Effect::new("survey:record", "1.0.0", "idempotent").workspace("write")
    .handler(|args, ctx| async move { /* ctx.workspace */ Ok(json!("ok")) });
let inspect = Agent::new("survey:inspect-rs", "1.0.0")
    .requires("survey:record", "^1")
    .state("inspect", |ctx, data| async move {
        let path = ctx.effect("survey:record", json!({"site": ctx.input["site"]})).await?;
        Ok((done(path), data))
    });
Worker::new(url).agent(inspect).effect(record).run().await?;
```

## Choosing where things run

- The data plane is HTTP by default (`listen`, `advertise` for the URL others reach). On one host
  it can be a Unix socket (`ipc`).
- Effects that need a run's workspace receive a grant: a local folder (`path`) or an S3 prefix
  (`s3-credentials`, signed with the worker's own AWS credentials). Results always go to an
  object the engine granted.
