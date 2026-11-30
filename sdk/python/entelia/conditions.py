"""Join conditions (docs/plans/0.0.5.md §1.1): a rule over a selection of promises, or `&` / `|` of
rules, all evaluated on the run's frozen snapshot.

    All(sel)        every promise in sel resolved             takes all of sel
    Any(sel)        at least one resolved                     takes the resolved ones
    First(sel)      at least one resolved ok                  takes the ok one resolved earliest
    Quorum(n, sel)  at least n resolved ok                    takes the n ok ones resolved earliest

"Resolved" is any final resolution: ok, fail, unknown or cancelled. A selection is a label
(`"jobs"`), a filtered view (`ctx.promises(label="jobs").unjoined()`), or a `Selection`.
Conditions are flat: combine rules with `&` or with `|`, not both.

`ctx.joinable(cond)` evaluates the rule the engine evaluates; the engine re-checks every join on its
own copy of the snapshot and refuses one that does not hold.
"""

from __future__ import annotations

import typing as t
from dataclasses import dataclass


@dataclass(frozen=True)
class Selection:
    """A label (or, without one, ids across the agent's labels), filtered by kind and joined,
    optionally narrowed to ids. The engine refuses ids that are not the agent's own promises."""

    label: str | None
    kind: str | None = None  # "effect" | "child" | "timer"
    joined: str = "any"  # "any" | "unjoined" | "joined"
    ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.label is None and not self.ids:
            raise ValueError("a selection names a label or at least one id")

    def wire(self) -> dict[str, t.Any]:
        return {"label": self.label, "kind": self.kind, "joined": self.joined,
                "ids": sorted(self.ids, key=pid_order) if self.ids is not None else None}  # fmt: skip


def pid_order(pid: str) -> tuple[str, int, int]:
    """The engine's order of promise ids: agent, then step and position as numbers."""
    agent, _, rest = pid.rpartition("/")
    step, _, n = rest.partition(".")
    return (agent, int(step or 0), int(n or 0))


def selection(sel: t.Any) -> Selection:
    """Anything a condition accepts as a selection."""
    if isinstance(sel, Selection):
        return sel
    if isinstance(sel, str):
        return Selection(sel)
    make = getattr(sel, "selection", None)
    if callable(make):
        return make()
    raise TypeError(f"not a selection: {sel!r} (a label, ctx.promises(...), or a Selection)")


class Cond:
    """Rules combined with one operator."""

    def __init__(self, comb: str, rules: list[Rule]) -> None:
        self.comb = comb
        self.rules = rules

    def __and__(self, other: Cond) -> Cond:
        return _combine("and", self, other)

    def __or__(self, other: Cond) -> Cond:
        return _combine("or", self, other)

    def wire(self) -> dict[str, t.Any]:
        return {"comb": self.comb, "rules": [r.rule() for r in self.rules]}


def _combine(comb: str, a: Cond, b: Cond) -> Cond:
    for c in (a, b):
        if len(c.rules) > 1 and c.comb != comb:
            raise ValueError("conditions are flat: combine rules with & or with |, not both")
    return Cond(comb, [*a.rules, *b.rules])


class Rule(Cond):
    """One rule; also a one-rule condition."""

    def __init__(self, op: str, sel: t.Any, n: int | None = None) -> None:
        self.op = op
        self.n = n
        self.sel = selection(sel)
        super().__init__("and", [self])

    def rule(self) -> dict[str, t.Any]:
        out: dict[str, t.Any] = {"op": self.op, "sel": self.sel.wire()}
        if self.op == "quorum":
            out["n"] = self.n
        return out


def All(sel: t.Any) -> Rule:  # noqa: N802
    return Rule("all", sel)


def Any(sel: t.Any) -> Rule:  # noqa: N802
    return Rule("any", sel)


def First(sel: t.Any) -> Rule:  # noqa: N802
    return Rule("first", sel)


def Quorum(n: int, sel: t.Any) -> Rule:  # noqa: N802
    if n < 1:
        raise ValueError("a quorum is at least 1")
    return Rule("quorum", sel, n)


__all__ = ["All", "Any", "Cond", "First", "Quorum", "Rule", "Selection", "pid_order", "selection"]
