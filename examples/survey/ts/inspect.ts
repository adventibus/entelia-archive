// The survey's TypeScript worker: the `survey:inspect-ts` agent and the `survey:measure` effect
// (a condition score from the site's name). A Python `survey:run` spawns its children here and
// in Rust, in one durable tree.
//   node examples/survey/ts/inspect.ts --url http://127.0.0.1:8080
import { createHash } from "node:crypto";
import { defineAgent, defineEffect, done, Worker } from "../../../sdk/typescript/src/index.ts";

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

export const inspect = defineAgent({
  name: "survey:inspect-ts",
  version: "1.0.0",
  requires: { "survey:measure": "^1", "survey:record": "^1" },
  states: {
    async inspect(ctx) {
      const site = String(ctx.input.site);
      const found = await ctx.effect("survey:measure", { site });
      const file = await ctx.effect("survey:record", { site, finding: found });
      return done({ site, grade: found.grade, score: found.score, file, by: "typescript" });
    },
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
