"""The survey in Python: `survey:run` inspects each site in a child (TypeScript and Rust in turn),
joins them, and asks a person to approve the report.

    python examples/survey/python/survey.py --url http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import asyncio

from entelia import Agent, Done, Spawn, Wait, Worker, state

INSPECTORS = ("survey:inspect-ts", "survey:inspect-rs")


class Survey(Agent):
    name = "survey:run"
    version = "1.0.0"
    spawns = list(INSPECTORS)
    workspace = "write"
    input_schema = {"type": "object", "properties": {"sites": {"type": "array", "items": {"type": "string"}},
                                                     "crash": {"type": "array", "items": {"type": "string"}}},
                    "required": ["sites"]}  # fmt: skip
    start = "inspect"

    @state
    async def inspect(self, ctx, data):
        crash = set(ctx.input.get("crash") or [])
        children = {
            site: (INSPECTORS[n % 2], {"site": site, "crash": site in crash})
            for n, site in enumerate(ctx.input["sites"])
        }
        return Spawn(children, then="gather")

    @state
    async def gather(self, ctx, data):
        return Wait(join=list(ctx.input["sites"]), then="review")

    @state
    async def review(self, ctx, data):
        data["findings"] = sorted(
            (c["result"] for c in await ctx.children()), key=lambda f: f["site"]
        )
        grades = ", ".join(f"{f['site']}: {f['grade']}" for f in data["findings"])
        return Wait(answer={"name": "approve", "question": f"Approve the survey? {grades}", "schema": {"type": "boolean"}},
                    then="report")  # fmt: skip

    @state
    async def report(self, ctx, data):
        return Done({"approved": ctx.woke["answer"], "findings": data["findings"]})


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--worker-id", default=None)
    args = parser.parse_args()
    print(f"survey: python worker -> {args.url}", flush=True)
    await Worker(args.url, agents=[Survey], poll_wait=2, worker_id=args.worker_id).run()


if __name__ == "__main__":
    asyncio.run(main())
