"""The survey sample: one job across processes, hosts and storage.

survey    plan (shared/plan.md) ▸ one `inspect` child per site, in parallel ▸ collect their
          findings ▸ a person approves or rejects ▸ report (shared/report.md, `survey_report`)
inspect   measure the site (a Python tool) ▸ shared/sites/<site>.json ▸ publish `finding`

`crash` on a site makes its child kill its own process once, in the middle of its state, before
the finding is published: whoever runs the executors (a local process or a server) dies, and the
next one resumes the job from the store. The marker that it crashed lives in the workspace, so
it holds on any workspace provider.
"""

from __future__ import annotations

import json
import os

from entelia import Agent, Done, Spawn, Wait, state

CRASH_EXIT = 17


class Survey(Agent):
    start = "plan"

    @state
    async def plan(self, ctx, data):
        sites = list(ctx.input["sites"])
        lines = "\n".join(f"- {site}" for site in sites)
        await ctx.files.write("shared/plan.md", f"# Survey plan\n\n{lines}\n")
        crash = ctx.input.get("crash")
        data["children"] = [f"site{i + 1}" for i in range(len(sites))]
        return Spawn(
            {
                name: ("inspect", {"site": site, "crash": site == crash})
                for name, site in zip(data["children"], sites, strict=True)
            },
            then="wait",
        )

    @state
    async def wait(self, ctx, data):
        return Wait(join=data["children"], then="review")

    @state
    async def review(self, ctx, data):
        found = [(await ctx.read("finding", by=name)).payload for name in data["children"]]
        data["findings"] = found
        lowest = min(found, key=lambda f: f["score"])
        return Wait(
            answer={
                "name": "approve",
                "question": f"{len(found)} sites surveyed; the lowest is {lowest['site']} "
                f"({lowest['score']}, {lowest['grade']}). Approve the report?",
                "schema": {"enum": ["approve", "reject"]},
            },
            then="report",
        )

    @state
    async def report(self, ctx, data):
        approved = ctx.woke["answer"] == "approve"
        rows = "\n".join(f"| {f['site']} | {f['score']} | {f['grade']} |" for f in data["findings"])
        status = "approved" if approved else "rejected"
        text = f"# Survey report ({status})\n\n| site | score | grade |\n|---|---|---|\n{rows}\n"
        await ctx.files.write("shared/report.md", text)
        await ctx.write("survey_report", {"status": status, "findings": data["findings"]})
        return Done


class Inspect(Agent):
    start = "measure"

    @state
    async def measure(self, ctx, data):
        site = ctx.input["site"]
        found = await ctx.call("survey.measure", site=site)
        marker = f"home/{ctx.id}/private/crashed"
        if ctx.input.get("crash") and not await ctx.files.exists(marker):
            await ctx.files.write(marker, str(os.getpid()))
            os._exit(CRASH_EXIT)  # a power cut: no cleanup, nothing published
        await ctx.files.write(f"shared/sites/{site}.json", json.dumps(found))
        await ctx.write("finding", found)
        return Done
