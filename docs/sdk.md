# SDKs

Three SDKs speak the same [protocol](protocol.md) with the same model: an **agent** is a graph of
states whose decorators declare what each state *may* do, and whose bodies decide what it *does*,
returning one transition; an **effect** is a function with a policy. A worker serves agents,
effects, or both, and pulls its tasks from the engine. The three SDKs write the same canonical
definitions (`sdk/fixtures/`).

## Python (`pip install entelia`)

```python
from entelia import FINISH, Agent, All, Runtime, agent_ref, effect, effect_ref, state, timer


@effect("search:web", policy="read_only", version="1.0.0")
async def web(q: str) -> list[str]:
    return [f"a page about {q}"]


class Research(Agent):
    name = "research"
    version = "1.0.0"
    web = effect_ref("search:web", "^1")          # imports: what this agent may start
    review = agent_ref("reviewer", "^1")

    @state(start=True, to=["gather", FINISH], uses={web: 8})
    def plan(self, ctx):
        queries = ctx.input.get("queries") or []
        if not queries:
            return ctx.finish([])
        return ctx.emit([*(self.web(q=q) for q in queries), timer(60)], label="search", to="gather")

    @state(to=["write"])
    def gather(self, ctx):
        found = ctx.promises("search")
        if ctx.joinable(All(found.effects)):
            return ctx.join(All(found.effects), to="write")
        return ctx.pending()                       # runs again on the next resolution

    @state(to=[FINISH])
    def write(self, ctx):
        return ctx.finish(sum((r.value for r in ctx.results("search") if r.ok), []))


async with Runtime(".entelia", agents=[Research], effects=[web]) as rt:   # engine + worker
    print(await rt.result(await rt.start("research", {"queries": ["a", "b"]})))
```

| In a state | |
|---|---|
| reads | `ctx.input`, `ctx.data` (the context; committed with the transition), `ctx.promises(label, ids)` with `.effects`, `.children`, `.timers`, `.unjoined()`, `.resolved()`, `.ok()`, `.created_in(state)`, `.since(step)`, `.all_resolved`, `.ok_count`, `.open_count`; `ctx.results(label)` (the joined promises: `.value`, `.ok`, `.status`, `.error`), `ctx.events` (what activated this run), `ctx.messages`, `ctx.imports`, `ctx.joinable(cond)`, `ctx.evaluate(cond)` |
| conditions | `All(sel)`, `Any(sel)`, `First(sel)`, `Quorum(n, sel)`, combined with `&` or with `\|` (one operator per condition: for `(a & b) \| c`, test `ctx.joinable` of each part in the body); a selection is a label, a filtered view, or ids (`ctx.promises(ids=[...])`, across labels) |
| returns (one) | `ctx.go(to)`, `ctx.emit(items, label=, to=)`, `ctx.spawn(children, label=, to=)`, `ctx.join(cond, to=)`, `ctx.cancel(sel, to=)`, `ctx.signal(sel, sig, to=)`, `ctx.drop(sel, to=)`, `ctx.finish(result)`, `ctx.fail(error)`, or `ctx.pending()`; any of them takes `consume=` (messages) |
| effects | `@effect(name, policy=, version=, workspace=, timeout=, reconcile=)`; a parameter typed `EffectContext` gets the invocation (key, attempt, workspace grant, `progress`, `cancelled`); `fn.reconcile` registers the hook answering `Applied(...)` or `Absent()` |

A handler does no I/O: everything it reads is in the snapshot, and everything it changes is the
transition it returns. A handler that raises, or returns a transition its declaration does not
allow, faults the agent (an operator's CONT runs it again).

Also `Client`/`AsyncClient` (the management API), `Runtime` (an engine and a worker in one
process), `RuntimeManager` (`entelia runtime`), `entelia.engine` (find, install, launch the
binary), `entelia.testing`, and `LlmAgent` (`entelia.agents.llm`: a model with effects and agents
as tools, turn timers and late results). The CLI is
`entelia worker|runtime|engine|run|runs|status|promises|tasks|answer|decide|signal|publish|compile|agents|effects|workers|capabilities`.

## TypeScript (`sdk/typescript`, Node 23.6+, no dependencies)

```ts
import { All, defineAgent, defineEffect, effectRef, FINISH, state, Worker } from "@entelia/sdk";

const web = defineEffect({
  name: "search:web", version: "1.0.0", policy: "read_only",
  inputSchema: { type: "object", properties: { q: { type: "string" } }, required: ["q"] },
  handler: ({ q }) => [`a page about ${q}`],
});
const webRef = effectRef("search:web", "^1");
const research = defineAgent({
  name: "research", version: "1.0.0", imports: { web: webRef }, start: "plan",
  states: {
    plan: state({ to: ["gather"], uses: { web: 8 } }, (ctx) =>
      ctx.emit(ctx.input.queries.map((q: string) => webRef({ q })), { label: "search", to: "gather" })),
    gather: state({ to: [FINISH] }, (ctx) =>
      ctx.joinable(All("search")) ? ctx.finish(ctx.promises("search").values()) : ctx.pending()),
  },
});
await new Worker({ url: "http://127.0.0.1:8080", agents: [research], effects: [web] }).run();
```

## Rust (`sdk/rust`, the `entelia-sdk` crate)

```rust
let web = EffectDef::new("search:web", "1.0.0", "read_only")
    .handler(|_ctx, args: Value| async move { Ok(json!([format!("a page about {}", args["q"])])) });
let research = AgentDef::new("research", "1.0.0")
    .import_effect("web", "search:web", "^1")
    .state("plan", StateDecl::start().to(["gather"]).uses("web", 8), |ctx| {
        let calls: Vec<_> = ctx.input["queries"].as_array().unwrap().iter().map(|q| call("web", json!({"q": q}))).collect();
        Ok(ctx.emit(calls, "search", "gather")?)
    })
    .state("gather", StateDecl::new().to([FINISH]), |ctx| {
        if !ctx.joinable(&all("search")) { return Ok(ctx.pending()); }
        Ok(ctx.finish(json!(ctx.promises("search").values()))?)
    });
Worker::new(url).agent(research).effect(web).run().await?;
```

## Demos

`examples/` holds runnable demos with end-to-end tests (`examples/tests`): the quickstart, a
fan-out pipeline with a quorum, deadlines, retries, cancellation and late results, a supervisor of
nested children with respawns and TERM, an agentic assistant with tools, a turn timer, late
results and messages, recovery from faults, lost workers (Unknown, operator decisions, provider
reconcile) and engine restarts, and a survey across Python, TypeScript and Rust workers.

## Where things run

Workers pull tasks and accept no connections. Effects that need a run's workspace receive a
grant: a local folder (`path`) or an S3 prefix (`s3-credentials`, signed with the worker's own
credentials). Results always go to an object the engine granted, one per invocation epoch.
