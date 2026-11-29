import { strict as assert } from "node:assert";
import { spawn as run, type ChildProcess } from "node:child_process";
import { createHmac } from "node:crypto";
import { existsSync, mkdtempSync, statSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join as joinPath, resolve } from "node:path";
import { after, before, test } from "node:test";
import {
  ask, canonical, Client, defineAgent, defineEffect, digest, done, EffectError, join, spawn, verifyToken, Worker,
} from "../src/index.ts";

test("canonical JSON sorts keys and writes integral numbers without a fraction", () => {
  assert.equal(canonical({ b: [2.0, 0.5, "é"], a: 1 }), '{"a":1,"b":[2,0.5,"é"]}');
  assert.equal(digest({ a: 1, b: 2 }), digest({ b: 2, a: 1 }));
});

test("a token the key did not sign, or an expired one, is refused", () => {
  const body = Buffer.from(JSON.stringify({ inv: "i", exp: Date.now() / 1000 + 60 })).toString("base64url");
  const good = `${body}.${createHmac("sha256", "k").update(body).digest("base64url")}`;
  assert.equal(verifyToken("k", good).inv, "i");
  assert.throws(() => verifyToken("other", good));
  const old = Buffer.from(JSON.stringify({ inv: "i", exp: 1 })).toString("base64url");
  assert.throws(() => verifyToken("k", `${old}.${createHmac("sha256", "k").update(old).digest("base64url")}`));
});

test("definitions carry a digest of their declaration", () => {
  const a = defineAgent({ name: "t:a", version: "1.0.0", states: { async go() { return done(1); } } });
  const d = a.definition();
  assert.deepEqual(d.states, ["go"]);
  assert.match(d.digest, /^sha256:[0-9a-f]{64}$/);
  assert.throws(() => defineEffect({ name: "nocolon", policy: "read_only", handler: () => 1 }));
});

// ---- against an engine -----------------------------------------------------------------------
const root = resolve(import.meta.dirname, "../../..");
function engineBinary(): string | null {
  if (process.env.ENTELIA_ENGINE_BIN) return process.env.ENTELIA_ENGINE_BIN;
  const found = ["release", "debug"].map((k) => joinPath(root, "target", k, "entelia-engine")).filter(existsSync);
  return found.sort((a, b) => statSync(b).mtimeMs - statSync(a).mtimeMs)[0] ?? null;
}
const binary = engineBinary();
let engine: ChildProcess | null = null;
let url = "";

async function freePort(): Promise<number> {
  return new Promise((r) => {
    const s = createServer().listen(0, "127.0.0.1", () => {
      const port = (s.address() as { port: number }).port;
      s.close(() => r(port));
    });
  });
}

before(async () => {
  if (!binary) return;
  const port = await freePort();
  url = `http://127.0.0.1:${port}`;
  engine = run(binary, ["serve", "--port", String(port), "--data-dir", mkdtempSync(joinPath(tmpdir(), "entelia-ts-"))], { stdio: "ignore" });
  for (let i = 0; i < 200; i++) {
    try {
      if ((await fetch(`${url}/api/health`)).ok) return;
    } catch { /* not yet */ }
    await new Promise((r) => setTimeout(r, 50));
  }
  throw new Error("the engine did not start");
});
after(() => engine?.kill());

const add = defineEffect({
  name: "ts:add", version: "1.0.0", policy: "read_only",
  inputSchema: { type: "object", properties: { a: { type: "number" }, b: { type: "number" } }, required: ["a", "b"] },
  handler: ({ a, b }) => a + b,
});
const refuse = defineEffect({
  name: "ts:refuse", version: "1.0.0", policy: "read_only",
  handler: () => { throw new EffectError("not today", "rejected"); },
});
const note = defineEffect({
  name: "ts:note", version: "1.0.0", policy: "idempotent", workspace: "write",
  async handler({ text }, ctx) {
    await ctx.workspace!.write("note.txt", String(text));
    return await ctx.workspace!.list();
  },
});
const child = defineAgent({
  name: "ts:child", version: "1.0.0", requires: { "ts:add": "^1" },
  states: {
    async go(ctx) {
      const value = await ctx.effect("ts:add", { a: ctx.input.n, b: 1 });
      await ctx.publish("value", { value });
      return done(value);
    },
  },
});
const parent = defineAgent({
  name: "ts:parent", version: "1.0.0", spawns: ["ts:child"], requires: { "ts:refuse": "^1", "ts:note": "^1" }, workspace: "write",
  states: {
    async split() { return spawn({ one: { agent: "ts:child", input: { n: 1 } }, two: { agent: "ts:child", input: { n: 2 } } }, "gather"); },
    async gather() { return join(["one", "two"], "ask"); },
    async ask(ctx, data) {
      data.sum = (await ctx.children()).reduce((s, c) => s + c.result, 0);
      data.first = (await ctx.read("value", "one")).json().value;
      try {
        await ctx.effect("ts:refuse");
      } catch (e) {
        data.refused = (e as EffectError).kind;
      }
      data.files = await ctx.effect("ts:note", { text: "hi" });
      return ask({ name: "go", question: "Go?", schema: { type: "boolean" } }, "end");
    },
    async end(ctx, data) { return done({ sum: data.sum, first: data.first, refused: data.refused, files: data.files, answer: ctx.woke?.answer }); },
  },
});

test("a TypeScript worker runs agents and serves effects (HTTP and IPC)", { skip: !binary }, async () => {
  const effects = new Worker({ url, effects: [add, refuse, note], ipc: true });
  const agents = new Worker({ url, agents: [parent, child], pollWait: 2 });
  await effects.start();
  await agents.start();
  try {
    const client = new Client(url);
    const started = await client.start("ts:parent", {}, { run: "ts1" });
    let row = await client.wait(started.run, 30);
    const [question] = await client.questions("ts1");
    assert.equal(question.question, "Go?");
    await client.answer(question.question_id, true);
    row = await client.wait("ts1", 30, ["fault"]);
    assert.equal(row.status, "succeeded");
    assert.deepEqual(row.result, { sum: 5, first: 2, refused: "rejected", files: ["note.txt"], answer: true });
  } finally {
    await agents.stop();
    await effects.stop();
  }
});
