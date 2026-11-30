"""The survey in Python: `survey:run` inspects each site in a child (TypeScript and Rust in turn),
joins them all, and asks a person to approve the report.

    python examples/survey/python/survey.py --url http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import asyncio

from entelia import FINISH, Agent, All, Worker, agent_ref, effect_ref, state


class Survey(Agent):
    """Inspects sites in children across languages; a person approves the report."""

    name = "survey:run"
    version = "1.0.0"
    workspace = "write"
    input_schema = {"type": "object", "properties": {"sites": {"type": "array", "items": {"type": "string"}},
                                                     "crash": {"type": "array", "items": {"type": "string"}}},
                    "required": ["sites"]}  # fmt: skip
    ts = agent_ref("survey:inspect-ts", "^1")
    rs = agent_ref("survey:inspect-rs", "^1")
    ask = effect_ref("human:ask", "^1")

    @state(start=True, to=["gather"], uses={ts: 16, rs: 16})
    def inspect(self, ctx):
        crash = set(ctx.input.get("crash") or [])
        inspectors = (self.ts, self.rs)
        children = [inspectors[n % 2](site=s, crash=s in crash) for n, s in enumerate(ctx.input["sites"])]
        return ctx.spawn(children, label="sites", to="gather")

    @state(to=["review"])
    def gather(self, ctx):
        if not ctx.joinable(All("sites")):
            return ctx.pending()
        return ctx.join(All("sites"), to="review")

    @state(to=["report"], uses={ask: 1})
    def review(self, ctx):
        ctx.data["findings"] = sorted((r.value for r in ctx.results("sites")), key=lambda f: f["site"])
        grades = ", ".join(f"{f['site']}: {f['grade']}" for f in ctx.data["findings"])
        question = f"Approve the survey? {grades}"
        return ctx.emit(self.ask(question=question, schema={"type": "boolean"}), label="approval", to="report")

    @state(to=[FINISH])
    def report(self, ctx):
        a = ctx.promises("approval")
        if not a.all_resolved:
            return ctx.pending()
        return ctx.finish({"approved": a[0].value, "findings": ctx.data["findings"]})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--worker-id", default=None)
    args = parser.parse_args()
    print(f"survey: python worker -> {args.url}", flush=True)
    await Worker(args.url, agents=[Survey], poll_wait=2, worker_id=args.worker_id).run()


if __name__ == "__main__":
    asyncio.run(main())
