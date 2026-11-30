import { strict as assert } from "node:assert";
import { spawn as run, type ChildProcess } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join as joinPath, resolve } from "node:path";
import { after, before, describe, test } from "node:test";
import {
  agentRef, All, AgentDefinitionError, call, canonical, child, Client, Context, defineAgent, defineEffect, digest, effectRef,
  EffectError, FAIL, FINISH, First, Quorum, Selection, state, timer, TransitionError, Worker,
} from "../src/index.ts";

// ---- the agents and effects of the tests (the same as sdk/python/tests/demo.py) ---------------

const add = defineEffect({
  name: "math:add", version: "1.0.0", policy: "read_only", description: "Add two numbers.",
  inputSchema: { properties: { a: { title: "A", type: "number" }, b: { title: "B", type: "number" } }, required: ["a", "b"], type: "object" },
  outputSchema: { type: "number" },
  handler: ({ a, b }) => a + b,
});

const note = defineEffect({
  name: "files:note", version: "1.0.0", policy: "idempotent", workspace: "write", description: "Write a file in the run's workspace.",
  inputSchema: { properties: { path: { type: "string" }, text: { type: "string" } }, required: ["path", "text"], type: "object" },
  async handler({ path, text }, ctx) {
    await ctx.workspace!.write(path, text);
    return { path, files: await ctx.workspace!.list(), text: await ctx.workspace!.readText(path) };
  },
});

const refuse = defineEffect({
  name: "demo:fail", version: "1.0.0", policy: "read_only",
  handler: ({ why }) => {
    throw new EffectError(why, "refused", { why });
  },
});

const plus = effectRef("math:add", "^1");

const Add = defineAgent({
  name: "demo:add", version: "1.0.0", description: "Adds its two inputs with one effect call.",
  imports: { plus }, start: "add",
  states: {
    add: state({ to: ["done"], uses: { plus: 1 } }, (ctx) => ctx.emit(plus({ a: ctx.input.a, b: ctx.input.b }), { label: "sum", to: "done" })),
    done: state({ to: [FINISH, FAIL] }, (ctx) => {
      const s = ctx.promises("sum");
      if (!s.allResolved) return ctx.pending();
      return s.at(0).ok ? ctx.finish(s.at(0).value) : ctx.fail(s.at(0).error);
    }),
  },
});

const adder = agentRef("demo:add", "^1");
const ask = effectRef("human:ask", "^1");

const Total = defineAgent({
  name: "demo:total", version: "1.0.0", description: "Spawns two adders, joins both, asks for a factor, and multiplies.",
  imports: { adder, ask }, start: "split",
  states: {
    split: state({ to: ["gather"], uses: { adder: 2 } }, (ctx) => ctx.spawn([adder({ a: 1, b: 2 }), adder({ a: 3, b: 4 })], { label: "parts", to: "gather" })),
    gather: state({ to: ["scale"] }, (ctx) => (ctx.joinable(All("parts")) ? ctx.join(All("parts"), { to: "scale" }) : ctx.pending())),
    scale: state({ to: ["multiply"], uses: { ask: 1 } }, (ctx) => {
      ctx.data.sum = ctx.results("parts").reduce((a, r) => a + r.value, 0);
      return ctx.emit(ask({ question: "Multiply by?", schema: { type: "integer" } }), { label: "factor", to: "multiply" });
    }),
    multiply: state({ to: [FINISH] }, (ctx) => {
      const f = ctx.promises("factor");
      if (!f.allResolved) return ctx.pending();
      return ctx.finish({ total: ctx.data.sum * f.at(0).value });
    }),
  },
});

const Race = defineAgent({
  name: "demo:race", version: "1.0.0", description: "First of three adders wins; a timer bounds the wait; the losers are cancelled.",
  imports: { plus }, start: "go",
  states: {
    go: state({ to: ["arm"], uses: { plus: 3 } }, (ctx) => ctx.emit([0, 1, 2].map((i) => plus({ a: i, b: i })), { label: "tries", to: "arm" })),
    arm: state({ to: ["wait"] }, (ctx) => ctx.emit(timer(30), { label: "deadline", to: "wait" })),
    wait: state({ to: ["take", "late"] }, (ctx) => {
      if (ctx.joinable(First("tries"))) return ctx.join(First("tries"), { to: "take" });
      if (ctx.joinable(All("deadline"))) return ctx.join(All("deadline"), { to: "late" });
      return ctx.pending();
    }),
    take: state({ to: [FINISH] }, (ctx) => ctx.finish({ first: ctx.results("tries").map((r) => r.value) })),
    late: state({ to: [FAIL] }, (ctx) => ctx.fail("too late")),
  },
});

/** A race the timer wins: nobody serves its effect, which is cancelled before the agent finishes
 * (an agent ends once every promise it owns is settled). */
const Late = defineAgent({
  name: "demo:late", version: "1.0.0", imports: { slow: effectRef("demo:unserved", "^1") }, start: "go",
  states: {
    go: state({ to: ["wait"], uses: { slow: 1 } }, (ctx) => ctx.emit([call("slow", {}), timer(0.5)], { label: "tries", to: "wait" })),
    wait: state({ to: ["out"] }, (ctx) => {
      const tries = ctx.promises("tries");
      return ctx.joinable(First(tries.timers)) ? ctx.cancel(tries.effects, { to: "out" }) : ctx.pending();
    }),
    out: state({ to: [FINISH] }, (ctx) => {
      const tries = ctx.promises("tries");
      return ctx.finish({ timer: tries.timer!.status, effect: tries.effects.at(0).status });
    }),
  },
});
const unserved = defineEffect({ name: "demo:unserved", version: "1.0.0", policy: "read_only", handler: () => null });

const Writer = defineAgent({
  name: "demo:writer", version: "1.0.0", workspace: "write", imports: { write: effectRef("files:note", "^1") }, start: "go",
  states: {
    go: state({ to: ["done"], uses: { write: 1 } }, (ctx) => ctx.emit(call("write", { path: "notes/a.txt", text: ctx.input.text }), { label: "w", to: "done" })),
    done: state({ to: [FINISH] }, (ctx) => {
      const w = ctx.promises("w");
      return w.allResolved ? ctx.finish(w.at(0).value) : ctx.pending();
    }),
  },
});

const Careful = defineAgent({
  name: "demo:careful", version: "1.0.0", description: "An effect error reaches the agent as a failed promise with its class.",
  imports: { bad: effectRef("demo:fail", "^1") }, start: "try_it",
  states: {
    try_it: state({ to: ["check"], uses: { bad: 1 } }, (ctx) => ctx.emit(call("bad", { why: "no stock" }), { label: "try", to: "check" })),
    check: state({ to: [FINISH] }, (ctx) => {
      const t = ctx.promises("try");
      if (!t.allResolved) return ctx.pending();
      return ctx.finish({ status: t.at(0).status, error: t.at(0).error });
    }),
  },
});

/** A handler that breaks its declaration: the step faults. */
const Rogue = defineAgent({
  name: "demo:rogue", version: "1.0.0", start: "go",
  states: { go: state({ to: [FINISH] }, (ctx) => ctx.go("elsewhere")) },
});

// ---- without an engine -----------------------------------------------------------------------

test("canonical JSON sorts keys and writes integral numbers without a fraction", () => {
  assert.equal(canonical({ b: [2.0, 0.5, "é"], a: 1, u: undefined }), '{"a":1,"b":[2,0.5,"é"]}');
  assert.equal(digest({ a: 1, b: 2 }), digest({ b: 2, a: 1 }));
});

const fixtures = JSON.parse(readFileSync(resolve(import.meta.dirname, "../../fixtures/definitions.json"), "utf8"));

test("definitions are the same bytes as the other SDKs' (sdk/fixtures/definitions.json)", () => {
  const ours: Record<string, { definition(): object; canonical(): string; digest(): string }> = {
    "demo:add": Add, "demo:total": Total, "demo:race": Race, "math:add": add,
  };
  assert.deepEqual(Object.keys(ours).sort(), Object.keys(fixtures).sort());
  for (const [name, d] of Object.entries(ours)) {
    const want = fixtures[name];
    assert.deepEqual(d.definition(), want.definition, name);
    assert.equal(d.canonical(), want.canonical, name);
    assert.equal(canonical(want.definition), want.canonical, name);
    assert.equal(d.digest(), want.digest, name);
  }
});

test("canonical JSON is the shared fixture (sdk/fixtures/canonical.json)", () => {
  const fixture = JSON.parse(readFileSync(resolve(import.meta.dirname, "../../fixtures/canonical.json"), "utf8"));
  for (const c of fixture.cases) assert.equal(canonical(JSON.parse(c.json)), c.canonical, c.json);
});

test("a definition declares only what may happen, and is checked", () => {
  const d = Total.definition();
  assert.equal(d.start, "split");
  assert.deepEqual(d.states.split, { to: ["gather"], uses: { adder: 2 } });
  assert.deepEqual(d.imports, { adder: { agent: "demo:add", range: "^1" }, ask: { effect: "human:ask", range: "^1" } });
  const go = (ctx: Context) => ctx.pending();
  assert.throws(() => defineAgent({ name: "t:a", start: "finish", states: { finish: state({ to: [FINISH] }, go) } }), AgentDefinitionError);
  assert.throws(() => defineAgent({ name: "t:a", start: "a", states: { a: state({ to: ["nowhere"] }, go) } }), AgentDefinitionError);
  assert.throws(() => defineAgent({ name: "t:a", start: "a", states: { a: state({ to: [FINISH], uses: { x: 1 } }, go) } }), AgentDefinitionError);
  assert.throws(() => defineAgent({ name: "t:a", start: "b", states: { a: state({ to: [FINISH] }, go) } }), AgentDefinitionError);
  assert.throws(() => defineAgent({ name: "t:a", start: "a", states: { a: state({ to: [] }, go) } }), AgentDefinitionError);
  const bare = defineAgent({ name: "t:a", start: "a", states: { a: state({ to: [FINISH] }, go) } });
  assert.deepEqual(bare.definition(), {
    kind: "agent", name: "t:a", version: "0.1.0", description: "", workspace: "none", input_schema: null, imports: {}, start: "a",
    states: { a: { to: ["finish"], uses: {} } },
  });
  assert.throws(() => defineEffect({ name: "nocolon", policy: "read_only", handler: () => 1 }));
  assert.throws(() => defineEffect({ name: "a:b", policy: "sometimes" as any, handler: () => 1 }));
  assert.deepEqual(defineEffect({ name: "a:b", policy: "idempotent", handler: () => 1 }).definition().input_schema, { properties: {}, type: "object" });
});

function task(st: string, promises: Record<string, any> = {}, decl: any = { to: ["next"], uses: { plus: 2 } }, data: any = {}) {
  return {
    run: "r", agent: "r", state: st, step: 3, input: {}, data, declaration: decl,
    imports: { plus: { kind: "effect", effect: "math:add", version: "1.0.0" } },
    snapshot: { seq: 1, promises, messages: [] },
  };
}

test("the context checks the declaration and joins as the engine does", () => {
  const ps = {
    "r/1.0": { kind: "effect", status: "ok", label: "x", value: { inline: 1 }, rs: 2, joined: null },
    "r/1.1": { kind: "effect", status: "ok", label: "x", value: { inline: 2 }, rs: 1, joined: null },
    "r/1.2": { kind: "effect", status: "pending", label: "x", rs: 0, joined: null },
  };
  const ctx = new Context(task("s", ps));
  assert.equal(ctx.joinable(All("x")), false);
  assert.deepEqual(ctx.evaluate(First("x")), [true, ["r/1.1"]]); // resolved earliest
  assert.deepEqual(ctx.evaluate(Quorum(2, "x")), [true, ["r/1.1", "r/1.0"]]);
  const t = ctx.join(First("x"), { to: "next" });
  assert.deepEqual(t.body, {
    kind: "transition",
    transition: { to: "next", action: { kind: "join", cond: { comb: "and", rules: [{ op: "first", sel: { label: "x", kind: null, joined: "any", ids: null } }] } }, ctx: {}, consume: [] },
  });
  assert.throws(() => ctx.go("elsewhere"), TransitionError);
  assert.throws(() => ctx.emit([plus({ a: 1, b: 2 }), plus({ a: 1, b: 2 }), plus({ a: 1, b: 2 })], { label: "y", to: "next" }), TransitionError); // three of at most two
  assert.throws(() => ctx.join(All("x"), { to: "next" }), TransitionError); // does not hold
  assert.deepEqual(ctx.promises("x").unjoined().resolved().ids, ["r/1.0", "r/1.1"]);
  assert.deepEqual(ctx.promises("x").ok().values(), [1, 2]);
  assert.deepEqual(new Context(task("s"), {}, null).pending().body, { kind: "pending" });
});

test("a join records only the members not joined before", () => {
  const ps = {
    "r/1.0": { kind: "effect", status: "ok", label: "x", value: { inline: 1 }, rs: 1, joined: 2 }, // joined at step 2
    "r/1.1": { kind: "effect", status: "ok", label: "x", value: { inline: 2 }, rs: 2, joined: null },
    "r/1.2": { kind: "effect", status: "ok", label: "x", value: { inline: 3 }, rs: 3, joined: null },
  };
  const ctx = new Context(task("s", ps));
  // the rule picks among all members (the joined r/1.0 is earliest), then the joined are left out
  assert.deepEqual(ctx.evaluate(First("x")), [true, []]);
  assert.deepEqual(ctx.evaluate(Quorum(2, "x")), [true, ["r/1.1"]]);
  assert.deepEqual(ctx.evaluate(All("x")), [true, ["r/1.1", "r/1.2"]]);
  assert.equal(ctx.joinable(First("x")), true);
});

test("an id the run cannot see is an error, not left out", () => {
  const ctx = new Context({ run: "r", agent: "r", state: "s", step: 3, input: {}, data: {}, declaration: { to: ["next"], uses: {} },
    snapshot: { seq: 1, promises: { "r/1.1": { kind: "effect", status: "ok", label: "a", rs: 1, joined: null } }, messages: [] } });
  assert.throws(() => ctx.promises(null, ["r/1.1", "r/9.9"]), TransitionError);
  assert.throws(() => ctx.promises("b", ["r/1.1"]), TransitionError);
  assert.deepEqual(ctx.promises(null, ["r/1.1"]).ids, ["r/1.1"]);
});

test("ids select across labels and results are promise views", () => {
  const ps = {
    "r/1.1": { kind: "effect", status: "ok", label: "a", value: { inline: 1 }, rs: 2, joined: 3 },
    "r/1.2": { kind: "effect", status: "fail", label: "a", error: { class: "x" }, rs: 3, joined: 3 },
    "r/2.1": { kind: "timer", status: "ok", label: "b", rs: 4, joined: null },
  };
  const t: any = task("s", ps);
  t.snapshot.events = [{ kind: "resolved", promise: "r/2.1", status: "ok", seq: 4 }];
  const ctx = new Context(t);
  const both = ctx.promises(null, ["r/2.1", "r/1.2"]);
  assert.deepEqual(both.selection().wire(), { label: null, kind: null, joined: "any", ids: ["r/1.2", "r/2.1"] });
  assert.deepEqual(ctx.evaluate(All(both)), [true, ["r/2.1"]]); // r/1.2 was joined before
  assert.deepEqual(ctx.cancel(both, { to: "next" }).body.transition.action, { kind: "cancel", sel: { label: null, kind: null, joined: "any", ids: ["r/1.2", "r/2.1"] } });
  assert.throws(() => ctx.promises().selection()); // neither a label nor ids
  assert.throws(() => new Selection(null));
  const rs = ctx.results("a");
  assert.deepEqual(rs.filter((r) => r.ok).map((r) => r.value), [1]);
  assert.deepEqual(rs.filter((r) => !r.ok).map((r) => r.error), [{ class: "x" }]);
  assert.deepEqual(ctx.events, [{ kind: "resolved", promise: "r/2.1", status: "ok", seq: 4 }]);
  assert.deepEqual(new Context(task("s")).events, []);
});

test("a heartbeat drops only the lease the engine dropped", () => {
  const w = new Worker({ url: "http://127.0.0.1:1", log: () => undefined }) as any;
  w.running.set("r|a", { run: "r", agent: "a", ep: 2, credential: "new" }); // a newer step of the same agent
  w.running.set("r|i", { run: "r", invocation: "i", ep: 1, credential: "c1" });
  w.running.set("r|b", { run: "r", agent: "b", ep: 1, credential: "cb" });
  w.applyBeat({ drop: [{ run: "r", agent: "a", credential: "old" }, { run: "r", invocation: "i", credential: "c1" }, { run: "r", agent: "zz", credential: "x" }] });
  assert.deepEqual([...w.running.keys()].sort(), ["r|a", "r|b"]);
  assert.equal(w.running.get("r|a").credential, "new");
});

test("transitions have the wire bodies of the Python SDK", () => {
  const ctx = new Context(task("s", {}, { to: ["next", FINISH, FAIL], uses: { plus: 2, kid: 1 } }, { n: 1 }));
  ctx.data.n = 2;
  const emit = ctx.emit([plus({ a: 1, b: 2 }), timer(30), timer(1.5)], { label: "y", to: "next", consume: ["r/1.0", { id: "r/1.1" }] });
  assert.equal(JSON.stringify(emit.body), JSON.stringify({
    kind: "transition",
    transition: { to: "next", action: { kind: "emit", label: "y", items: [{ kind: "effect", import: "plus", args: { a: 1, b: 2 } },
      { kind: "timer", seconds: 30 }, { kind: "timer", seconds: 1.5 }] }, ctx: { n: 2 }, consume: ["r/1.0", "r/1.1"] },
  }));
  const kid = agentRef("demo:add");
  assert.throws(() => ctx.spawn(kid({ a: 1 }), { label: "k", to: "next" }), TransitionError); // not an import
  const spawn = ctx.spawn(child("kid", { a: 1 }), { label: "k", to: "next" });
  assert.deepEqual(spawn.body.transition.action, { kind: "spawn", label: "k", children: [{ import: "kid", input: { a: 1 } }] });
  assert.deepEqual(ctx.finish().body.transition, { to: "finish", action: { kind: "finish", result: null }, ctx: { n: 2 }, consume: [] });
  assert.deepEqual(ctx.fail({ why: 1 }).body.transition.action, { kind: "fail", error: { why: 1 } });
  const sel = new Selection("y", "effect", "unjoined", ["r/10.0", "r/2.1", "r/2.0"]);
  assert.deepEqual(ctx.cancel(sel, { to: "next" }).body.transition.action, {
    kind: "cancel", sel: { label: "y", kind: "effect", joined: "unjoined", ids: ["r/2.0", "r/2.1", "r/10.0"] },
  });
  assert.deepEqual(ctx.signal("y", "STOP", { to: "next" }).body.transition.action, { kind: "signal", sel: { label: "y", kind: null, joined: "any", ids: null }, sig: "STOP" });
  assert.deepEqual(ctx.drop(ctx.promises("y").effects.unjoined(), { to: "next" }).body.transition.action, {
    kind: "drop", sel: { label: "y", kind: "effect", joined: "unjoined", ids: null },
  });
  assert.deepEqual(All("a").or(First("b")).wire(), { comb: "or", rules: [
    { op: "all", sel: { label: "a", kind: null, joined: "any", ids: null } },
    { op: "first", sel: { label: "b", kind: null, joined: "any", ids: null } }] });
  assert.deepEqual(Quorum(2, "a").rule(), { op: "quorum", sel: { label: "a", kind: null, joined: "any", ids: null }, n: 2 });
  assert.throws(() => All("a").and(All("b")).or(All("c"))); // conditions are flat
  assert.throws(() => Quorum(0, "a"));
});

// ---- against an engine -----------------------------------------------------------------------

const root = resolve(import.meta.dirname, "../../..");
function engineBinary(): string | null {
  if (process.env.ENTELIA_ENGINE_BIN) return process.env.ENTELIA_ENGINE_BIN;
  const found = ["release", "debug"].map((k) => joinPath(root, "target", k, "entelia-engine")).filter(existsSync);
  return found.sort((a, b) => statSync(b).mtimeMs - statSync(a).mtimeMs)[0] ?? null;
}
const binary = engineBinary();

async function freePort(): Promise<number> {
  return new Promise((r) => {
    const s = createServer().listen(0, "127.0.0.1", () => {
      const port = (s.address() as { port: number }).port;
      s.close(() => r(port));
    });
  });
}

describe("on an engine", { skip: binary ? false : "no entelia-engine binary (build it, or set ENTELIA_ENGINE_BIN)" }, () => {
  let engine: ChildProcess | null = null;
  let folder = "";
  let url = "";
  let client: Client;
  let agents: Worker;
  let effects: Worker;

  before(async () => {
    const port = await freePort();
    url = `http://127.0.0.1:${port}`;
    folder = mkdtempSync(joinPath(tmpdir(), "entelia-ts-"));
    engine = run(binary!, ["serve", "--port", String(port), "--data-dir", folder], { stdio: "ignore" });
    client = new Client(url);
    for (let i = 0; ; i++) {
      try {
        await client.health();
        break;
      } catch {
        if (i > 400) throw new Error("the engine did not start");
        await new Promise((r) => setTimeout(r, 50));
      }
    }
    // effects in one worker, agents in another: each is a session of its own
    effects = new Worker({ url, effects: [add, note, refuse], pollWait: 5 });
    agents = new Worker({ url, agents: [Add, Total, Race, Late, Writer, Careful, Rogue], pollWait: 5 });
    await client.publish(unserved.definition()); // published, served by nobody: its invocation stays open
    await effects.start();
    await agents.start();
    effects.serve();
    agents.serve();
  });

  after(async () => {
    await agents?.stop(5);
    await effects?.stop(5);
    engine?.kill();
    if (folder) rmSync(folder, { recursive: true, force: true });
  });

  async function result(runId: string): Promise<any> {
    const row = await client.wait(runId, 60);
    assert.equal(row.status, "done", `${runId} is ${row.status}: ${JSON.stringify(row.result)} ${JSON.stringify(row.attention)}`);
    return row.result;
  }

  test("an effect call, a pending step, and a finish", async () => {
    const { run: id } = await client.start("demo:add", { a: 2, b: 5 });
    assert.equal(await result(id), 7);
    const steps = (await client.steps(id)).items.map((e: any) => e.kind);
    assert.ok(steps.includes("step.committed"));
  });

  test("children spawned, all joined, and a person asked through the API", async () => {
    const { run: id } = await client.start("demo:total", {}, { run: "ts-total" });
    assert.equal(id, "ts-total");
    const row = await client.wait(id, 60);
    assert.equal(row.status, "attention");
    const [task] = (await client.tasks()).items.filter((t: any) => t.run === id);
    assert.equal(task.question, "Multiply by?");
    await client.answer(id, task.id, 10);
    assert.deepEqual(await result(id), { total: 100 });
    const detail = await client.run(id);
    assert.deepEqual(detail.agents.map((a: any) => a.life).sort(), ["done", "done", "done"]);
  });

  test("the first of a race wins over its timer", async () => {
    const out = await result((await client.start("demo:race")).run);
    assert.equal(out.first.length, 1);
    assert.ok([0, 2, 4].includes(out.first[0]));
  });

  test("a timer wins a race nobody else runs", async () => {
    const out = await result((await client.start("demo:late")).run);
    assert.deepEqual(out, { timer: "ok", effect: "cancelled" });
  });

  test("an effect error reaches the agent as a failed promise with its class", async () => {
    const out = await result((await client.start("demo:careful")).run);
    assert.equal(out.status, "fail");
    assert.equal(out.error.class, "refused");
    assert.deepEqual(out.error.details, { why: "no stock" });
  });

  test("an effect writes in the run's workspace", async () => {
    const out = await result((await client.start("demo:writer", { text: "hello" })).run);
    assert.deepEqual(out, { path: "notes/a.txt", files: ["notes/a.txt"], text: "hello" });
  });

  test("a handler that breaks its declaration faults the step", async () => {
    const id = (await client.start("demo:rogue")).run;
    const row = await client.wait(id, 60);
    assert.equal(row.status, "attention");
    assert.equal(row.attention[0].kind, "fault");
  });
});
