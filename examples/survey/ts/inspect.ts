// The survey's TypeScript worker: the `survey:inspect-ts` agent and the `survey:measure` effect
// (a condition score from the site's name). A Python `survey:run` spawns its children here and
// in Rust, in one durable tree.
//   node examples/survey/ts/inspect.ts --url http://127.0.0.1:8080
import { createHash } from "node:crypto";
import { defineAgent, defineEffect, effectRef, FAIL, FINISH, state, Worker } from "../../../sdk/typescript/src/index.ts";

export const measure = defineEffect({
  name: "survey:measure",
  version: "1.0.0",
  policy: "read_only",
  description: "Measure a site: a condition score (0 to 100) and the class it falls in.",
  inputSchema: { type: "object", properties: { site: { type: "string" } }, required: ["site"] },
  handler({ site }) {
    const score = Math.floor((createHash("sha256").update(String(site)).digest()[0] * 100) / 255);
    const grade = score >= 60 ? "good" : score >= 30 ? "fair" : "poor";
    return { site, score, grade };
  },
});

const measureRef = effectRef("survey:measure", "^1");
const recordRef = effectRef("survey:record", "^1");

export const inspect = defineAgent({
  name: "survey:inspect-ts",
  version: "1.0.0",
  description: "Inspects one site: measures it, records the finding in the workspace.",
  workspace: "write",
  imports: { measure: measureRef, record: recordRef },
  start: "inspect",
  states: {
    inspect: state({ to: ["record"], uses: { measure: 1 } }, (ctx) =>
      ctx.emit(measureRef({ site: String(ctx.input.site) }), { label: "measure", to: "record" })),
    record: state({ to: ["report", FAIL], uses: { record: 1 } }, (ctx) => {
      const m = ctx.promises("measure");
      if (!m.allResolved) return ctx.pending();
      if (!m.at(0).ok) return ctx.fail(m.at(0).error);
      ctx.data.finding = m.at(0).value;
      return ctx.emit(recordRef({ site: String(ctx.input.site), finding: m.at(0).value }), { label: "record", to: "report" });
    }),
    report: state({ to: [FINISH, FAIL] }, (ctx) => {
      const r = ctx.promises("record");
      if (!r.allResolved) return ctx.pending();
      if (!r.at(0).ok) return ctx.fail(r.at(0).error);
      const f = ctx.data.finding;
      return ctx.finish({ site: f.site, grade: f.grade, score: f.score, file: r.at(0).value, by: "typescript" });
    }),
  },
});

if (import.meta.main) {
  const at = process.argv.indexOf("--url");
  const url = at > 0 ? process.argv[at + 1] : "http://127.0.0.1:8080";
  const named = process.argv.indexOf("--worker-id");
  const workerId = named > 0 ? process.argv[named + 1] : undefined;
  console.log(`survey-inspect: typescript worker -> ${url}`);
  await new Worker({ url, agents: [inspect], effects: [measure], pollWait: 2, workerId }).run();
}
