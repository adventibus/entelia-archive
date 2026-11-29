// The survey's `inspect` agent and `survey.measure` tool in TypeScript: the same behaviour as
// the Python ones (examples/survey/agents.py, tools.py), so a Python `survey` can spawn and join
// TypeScript children in one durable tree.
//   node examples/survey/ts/inspect.ts --url http://127.0.0.1:8080
import { createHash } from "node:crypto";
import { defineAgent, defineTool, done, Worker } from "../../../sdk/typescript/src/index.ts";

const CRASH_EXIT = 17;

export const measure = defineTool({
  name: "survey.measure",
  policy: "read_only",
  description: "Measure a site: a condition score (0 to 100) and the class it falls in.",
  inputSchema: { type: "object", properties: { site: { type: "string" } }, required: ["site"] },
  async handler({ site }) {
    const score = Math.floor((createHash("sha256").update(String(site)).digest()[0] * 100) / 255);
    const grade = score >= 60 ? "good" : score >= 30 ? "fair" : "poor";
    return { site, score, grade };
  },
});

export const inspect = defineAgent({
  name: "inspect",
  version: "1.0.0-ts",
  tools: ["survey.measure"],
  writes: ["finding"],
  states: {
    async measure(ctx) {
      const site = String(ctx.input.site);
      const found = await ctx.call("survey.measure", { site });
      const marker = `home/${ctx.id}/private/crashed`;
      if (ctx.input.crash && !(await ctx.files.exists(marker))) {
        await ctx.files.write(marker, String(process.pid));
        process.exit(CRASH_EXIT); // a power cut: no cleanup, nothing published
      }
      await ctx.files.write(`shared/sites/${site}.json`, JSON.stringify(found));
      await ctx.write("finding", found);
      return done();
    },
  },
});

if (import.meta.main) {
  const at = process.argv.indexOf("--url");
  const url = at > 0 ? process.argv[at + 1] : "http://127.0.0.1:8080";
  const id = process.argv.indexOf("--worker-id");
  const worker = new Worker({
    url,
    agents: [inspect],
    tools: [measure],
    workerId: id > 0 ? process.argv[id + 1] : undefined,
  });
  await worker.run((answer) =>
    console.error(`entelia worker ${worker.workerId} (typescript) serving ${answer.serves.join(", ")} for ${url}`),
  );
}
