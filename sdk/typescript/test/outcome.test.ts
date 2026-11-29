import { strict as assert } from "node:assert";
import { test } from "node:test";
import { ask, defineAgent, done, join, next, spawn } from "../src/index.ts";

test("an agent declares its states, start first, with a digest that follows its code", () => {
  const a = defineAgent({
    name: "a", version: "1.2.0", start: "b",
    states: { async a() { return done(); }, async b() { return next("a"); } },
  });
  const body = a.declaration();
  assert.deepEqual(body.states, ["b", "a"]);
  assert.equal(body.version, "1.2.0");
  assert.match(body.digest, /^sha256:[0-9a-f]{32}$/);
  const changed = defineAgent({
    name: "a", version: "1.2.0", start: "b",
    states: { async a() { return next("b"); }, async b() { return next("a"); } },
  });
  assert.notEqual(changed.declaration().digest, body.digest);
});

test("outcomes say what the agent asks for; the engine decides", () => {
  assert.deepEqual(next("x"), { kind: "state", state: "x" });
  assert.deepEqual(spawn({ c: { agent: "t", input: { n: 1 } } }, "wait"), {
    kind: "spawn", children: { c: { agent: "t", input: { n: 1 } } }, then: "wait",
  });
  assert.equal(join(["c"], "next").wait.kind, "join");
  assert.equal(ask({ name: "q", question: "ok?" }, "after").wait.kind, "answer");
});
