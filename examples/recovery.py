"""Faults and recovery: what happens when code breaks, workers die, and outcomes are unknown.

- `demo:flaky`: its handler raises the first time (a fault). The run needs attention; an
  operator's CONT runs the state again, and it goes on.
- `demo:payer`: calls `demo:charge`, a non-repeatable effect. When the effect's worker dies in the
  middle of the call, nobody knows whether the charge happened: the invocation becomes `unknown`
  and is never sent again. With `observe_unknown` (the default) the agent sees `unknown` and
  decides; with `observe_unknown: false` it waits until an operator decides the outcome.
- `demo:mover`: calls `demo:transfer`, a non-repeatable effect whose provider can tell, by key,
  whether a transfer was applied (`reconcile=True`). After its worker dies, another worker
  reconciles it from the ledger: the journal records that execution's result, not a guess.
- `demo:sleeper`: waits on a timer; the engine can be killed and restarted meanwhile, and the
  timer fires once.

The effects write to the folder `$DEMO_DIR`; with `$DEMO_HANG` set they hang after starting,
so that a test can kill their worker mid-call.

    entelia worker --agents recovery --effects recovery     # in this folder
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from entelia import FINISH, Absent, Agent, Applied, EffectContext, effect, effect_ref, state, timer

FLAKY_RUNS: dict[str, int] = {}


def _dir() -> Path:
    d = Path(os.environ.get("DEMO_DIR", ".entelia-recovery"))
    d.mkdir(parents=True, exist_ok=True)
    return d


async def _hang_if_asked(what: str, key: str) -> None:
    (_dir() / f"{what}.started").write_text(key)
    if os.environ.get("DEMO_HANG"):
        while True:
            await asyncio.sleep(3600)


@effect("demo:charge", policy="non_repeatable", version="1.0.0")
async def charge(ctx: EffectContext, amount: int) -> dict:
    """Charge an amount (not safe to repeat)."""
    await _hang_if_asked("charge", ctx.key)
    return {"charged": amount}


@effect("demo:transfer", policy="non_repeatable", version="1.0.0", reconcile=True)
async def transfer(ctx: EffectContext, amount: int) -> dict:
    """Move an amount; the ledger records every applied key."""
    ledger = _dir() / "ledger.jsonl"
    with ledger.open("a") as f:
        f.write(json.dumps({"key": ctx.key, "amount": amount}) + "\n")
    await _hang_if_asked("transfer", ctx.key)
    return {"moved": amount}


@transfer.reconcile
def transfer_applied(ctx: EffectContext):
    """Was this key applied? The ledger knows."""
    ledger = _dir() / "ledger.jsonl"
    for line in ledger.read_text().splitlines() if ledger.exists() else []:
        row = json.loads(line)
        if row["key"] == ctx.key:
            return Applied({"moved": row["amount"], "reconciled": True})
    return Absent()


class Flaky(Agent):
    """Raises in its first run (a bug that an operator works around), then finishes."""

    name = "demo:flaky"
    version = "1.0.0"

    @state(start=True, to=[FINISH])
    def go(self, ctx):
        FLAKY_RUNS[ctx.run] = FLAKY_RUNS.get(ctx.run, 0) + 1
        if FLAKY_RUNS[ctx.run] == 1:
            raise RuntimeError("the first run breaks")
        return ctx.finish({"runs": FLAKY_RUNS[ctx.run]})


class _Caller(Agent):
    """Calls one effect and finishes with how it resolved."""

    version = "1.0.0"

    @state(to=[FINISH])
    def done(self, ctx):
        p = ctx.promises("call")
        if not p.all_resolved:
            return ctx.pending()
        return ctx.finish({"status": p[0].status, "value": p[0].value, "error": p[0].error})


class Payer(_Caller):
    """Charges once and reports how the charge resolved."""

    name = "demo:payer"
    pay = effect_ref("demo:charge", "^1")

    @state(start=True, to=["done"], uses={pay: 1})
    def go(self, ctx):
        return ctx.emit(self.pay(amount=ctx.input["amount"]), label="call", to="done")


class Mover(_Caller):
    """Transfers once and reports how the transfer resolved."""

    name = "demo:mover"
    move = effect_ref("demo:transfer", "^1")

    @state(start=True, to=["done"], uses={move: 1})
    def go(self, ctx):
        return ctx.emit(self.move(amount=ctx.input["amount"]), label="call", to="done")


class Sleeper(Agent):
    """Waits on a timer, then finishes: a timer survives an engine restart and fires once."""

    name = "demo:sleeper"
    version = "1.0.0"

    @state(start=True, to=["wake"])
    def sleep(self, ctx):
        return ctx.emit(timer(ctx.input.get("seconds", 2)), label="alarm", to="wake")

    @state(to=[FINISH])
    def wake(self, ctx):
        alarm = ctx.promises("alarm")
        return ctx.finish({"fired": alarm[0].status}) if alarm.all_resolved else ctx.pending()


AGENTS = [Flaky, Payer, Mover, Sleeper]
EFFECTS = [charge, transfer]
