"""What a handler sees and returns (docs/plans/0.0.5.md §1.1, §3.2).

Reads never end the handler: `ctx.input`, `ctx.data`, `ctx.promises(...)`, `ctx.joinable(...)`,
`ctx.results(...)`, `ctx.messages`. Every change IS the end of the handler: it returns exactly one
transition (`ctx.go`, `ctx.emit`, `ctx.spawn`, `ctx.join`, `ctx.cancel`, `ctx.signal`, `ctx.drop`,
`ctx.finish`, `ctx.fail`) or `ctx.pending()`. The engine commits the transition with `ctx.data` as the
next context, or faults the step with the reason if it breaks the state's declaration.

Everything here is computed from the frozen snapshot of the run; nothing reaches outside.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

from .agent import FAIL, FINISH, Call, Child, Timer
from .conditions import Cond, Selection, pid_order, selection

STATUSES = ("pending", "ok", "fail", "unknown", "cancelled")


class TransitionError(ValueError):
    """A transition the state's declaration does not allow (reported to the engine as a fault)."""


@dataclass(frozen=True)
class Transition:
    """One transition (or pending): what a handler returns."""

    body: dict[str, Any]

    @property
    def pending(self) -> bool:
        return self.body.get("kind") == "pending"


@dataclass
class PromiseView:
    """One promise as the run's snapshot froze it: its resolution, joined, label, origin, value."""

    id: str
    kind: str
    status: str
    label: str
    value: Any = None
    error: Any = None
    joined: int | None = None
    rs: int = 0
    created: dict[str, Any] = field(default_factory=dict)
    child: str | None = None
    args: Any = None
    effect: str | None = None

    @property
    def resolved(self) -> bool:
        return self.status != "pending"

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def is_joined(self) -> bool:
        return self.joined is not None


class Promises:
    """A view of the snapshot's promises: one label, filtered."""

    def __init__(self, items: list[PromiseView], label: str | None, kind: str | None = None, joined: str = "any",
                 narrowed: bool = False) -> None:  # fmt: skip
        self._items = sorted(items, key=lambda p: pid_order(p.id))
        self.label = label
        self.kind = kind
        self.joined = joined
        self.narrowed = narrowed

    def _with(self, items: list[PromiseView], **kw: Any) -> Promises:
        args = {"label": self.label, "kind": self.kind, "joined": self.joined, "narrowed": self.narrowed, **kw}
        return Promises(items, **args)

    # ---- filters ----
    @property
    def effects(self) -> Promises:
        return self._with([p for p in self._items if p.kind == "effect"], kind="effect")

    @property
    def children(self) -> Promises:
        return self._with([p for p in self._items if p.kind == "child"], kind="child")

    @property
    def timers(self) -> Promises:
        return self._with([p for p in self._items if p.kind == "timer"], kind="timer")

    @property
    def timer(self) -> PromiseView | None:
        """The latest timer of this view (None if there is none)."""
        ts = self.timers._items
        return ts[-1] if ts else None

    def unjoined(self) -> Promises:
        return self._with([p for p in self._items if p.joined is None], joined="unjoined")

    def joined_(self) -> Promises:
        return self._with([p for p in self._items if p.joined is not None], joined="joined")

    def resolved(self) -> Promises:
        return self._with([p for p in self._items if p.resolved], narrowed=True)

    def ok(self) -> Promises:
        return self._with([p for p in self._items if p.ok], narrowed=True)

    def created_in(self, state: str) -> Promises:
        return self._with([p for p in self._items if p.created.get("state") == state], narrowed=True)

    def since(self, step: int) -> Promises:
        return self._with([p for p in self._items if p.created.get("step", 0) >= step], narrowed=True)

    # ---- summaries ----
    @property
    def all_resolved(self) -> bool:
        return all(p.resolved for p in self._items)

    @property
    def ok_count(self) -> int:
        return sum(1 for p in self._items if p.ok)

    @property
    def open_count(self) -> int:
        return sum(1 for p in self._items if not p.resolved)

    @property
    def ids(self) -> list[str]:
        return [p.id for p in self._items]

    def values(self) -> list[Any]:
        return [p.value for p in self._items]

    def selection(self) -> Selection:
        ids = tuple(self.ids) if self.narrowed else None
        if self.label is None and ids is None:
            raise ValueError("a selection names a label or ids: ctx.promises(label=...) or ctx.promises(ids=[...])")
        return Selection(self.label, self.kind, self.joined, ids)

    def __iter__(self) -> Iterator[PromiseView]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __getitem__(self, i: int) -> PromiseView:
        return self._items[i]

    def __bool__(self) -> bool:
        return bool(self._items)

    def __repr__(self) -> str:
        return f"Promises({self.label!r}, {[(p.id, p.status) for p in self._items]})"


def _items(xs: Any) -> list[Any]:
    if isinstance(xs, (Call, Child, Timer)):
        return [xs]
    return list(xs)


class Context:
    """The context of one run of one state: the frozen snapshot, and the transitions it may return."""

    def __init__(self, task: dict[str, Any], values: dict[str, Any] | None = None) -> None:
        self.task = task
        self.run: str = task["run"]
        self.agent: str = task["agent"]
        self.state: str = task["state"]
        self.step: int = task["step"]
        self.input: Any = task.get("input")
        self.data: dict[str, Any] = copy.deepcopy(task.get("data") or {})
        self.imports: dict[str, Any] = task.get("imports") or {}
        self.workspace = task.get("workspace")
        self.declaration: dict[str, Any] = task.get("declaration") or {}
        snap = task.get("snapshot") or {}
        self.seq: int = snap.get("seq", 0)
        self.messages: list[dict[str, Any]] = list(snap.get("messages") or [])
        #: What activated this run: the resolutions since the agent's last run, in order
        #: (`{"kind": "resolved", "promise", "status", "seq"}`). None: it entered its state, a
        #: message arrived, or CONT.
        self.events: list[dict[str, Any]] = list(snap.get("events") or [])
        values = values or {}
        self._promises: dict[str, PromiseView] = {}
        for pid, p in (snap.get("promises") or {}).items():
            self._promises[pid] = PromiseView(
                id=pid, kind=p.get("kind", ""), status=p.get("status", "pending"), label=p.get("label", ""),
                value=values.get(pid, _inline(p.get("value"))), error=p.get("error"), joined=p.get("joined"),
                rs=p.get("rs") or 0, created=p.get("created") or {}, child=p.get("child"), args=p.get("args"),
                effect=p.get("effect"),
            )  # fmt: skip

    # ---- reads -------------------------------------------------------------------------------
    def promises(self, label: str | None = None, ids: Iterable[str] | None = None) -> Promises:
        """The snapshot's promises of a label (or the given ids)."""
        items = list(self._promises.values())
        if label is not None:
            items = [p for p in items if p.label == label]
        if ids is not None:
            wanted = set(ids)
            # an id this run cannot see (unknown, another agent's, dropped) is an error, never
            # silently left out: a selection must not shrink unseen
            unseen = sorted(wanted - {p.id for p in items}, key=pid_order)
            if unseen:
                where = f"in label {label!r}" if label is not None else "in this agent's labels"
                raise TransitionError(f"no promise {', '.join(unseen)} {where}")
            items = [p for p in items if p.id in wanted]
        return Promises(items, label, narrowed=ids is not None)

    def results(self, label: str) -> list[PromiseView]:
        """The joined promises of a label, in id order: each with its status, value and error
        (`[r.value for r in ctx.results("search") if r.ok]`)."""
        return [p for p in self.promises(label=label) if p.joined is not None]

    def _members(self, sel: Selection) -> list[PromiseView]:
        out = []
        for p in self._promises.values():
            if sel.label is not None and p.label != sel.label:
                continue
            if sel.kind is not None and p.kind != sel.kind:
                continue
            if sel.joined == "unjoined" and p.joined is not None:
                continue
            if sel.joined == "joined" and p.joined is None:
                continue
            if sel.ids is not None and p.id not in sel.ids:
                continue
            out.append(p)
        return out

    def evaluate(self, cond: Cond) -> tuple[bool, list[str]]:
        """Whether a condition holds on the snapshot, and what a join would record (the engine's rules)."""

        def earliest(ps: list[PromiseView], n: int) -> list[str]:
            return [p.id for p in sorted(ps, key=lambda p: (p.rs, *pid_order(p.id)[1:]))[:n]]

        holds, taken = [], []
        for r in cond.rules:
            ms = self._members(r.sel)
            res = [p for p in ms if p.resolved]
            ok = [p for p in res if p.ok]
            if r.op == "all":
                h, t = len(res) == len(ms), [p.id for p in ms]
            elif r.op == "any":
                h, t = bool(res), [p.id for p in res]
            elif r.op == "first":
                h, t = bool(ok), earliest(ok, 1)
            else:
                h, t = len(ok) >= (r.n or 1), earliest(ok, r.n or 1)
            holds.append(h)
            if h:
                taken += [x for x in t if x not in taken]
        ok_ = all(holds) if cond.comb == "and" else any(holds)
        # the rule picks among all members; a join records only those not joined before
        return ok_, [x for x in taken if self._promises[x].joined is None]

    def joinable(self, cond: Cond) -> bool:
        return self.evaluate(cond)[0]

    # ---- transitions (each ends the handler) --------------------------------------------------
    def _check_target(self, to: str) -> None:
        allowed = self.declaration.get("to")
        if allowed is not None and to not in allowed:
            raise TransitionError(f"state {self.state} may not go to {to!r} (declared: {allowed})")

    def _check_uses(self, aliases: list[str]) -> None:
        uses = self.declaration.get("uses") or {}
        counts: dict[str, int] = {}
        for a in aliases:
            counts[a] = counts.get(a, 0) + 1
        for a, n in counts.items():
            if a not in uses:
                raise TransitionError(f"state {self.state} does not declare uses {a!r}")
            if n > uses[a]:
                raise TransitionError(f"state {self.state} may start at most {uses[a]} of {a!r}, not {n}")

    def _t(self, to: str, action: dict[str, Any], consume: Iterable[Any] | None) -> Transition:
        ids = [m["id"] if isinstance(m, dict) else m for m in (consume or [])]
        return Transition({"kind": "transition", "transition": {"to": to, "action": action, "ctx": self.data, "consume": ids}})

    def go(self, to: str, *, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(to)
        return self._t(to, {"kind": "go"}, consume)

    def emit(self, items: Any, *, label: str, to: str, consume: Iterable[Any] | None = None) -> Transition:
        items = _items(items)
        for it in items:
            if not isinstance(it, (Call, Timer)):
                raise TransitionError(f"emit takes effect calls and timers, not {it!r}")
        self._check_target(to)
        self._check_uses([it.alias for it in items if isinstance(it, Call)])
        return self._t(to, {"kind": "emit", "label": label, "items": [it.item() for it in items]}, consume)

    def spawn(self, children: Any, *, label: str, to: str, consume: Iterable[Any] | None = None) -> Transition:
        children = _items(children)
        for c in children:
            if not isinstance(c, Child):
                raise TransitionError(f"spawn takes agent calls, not {c!r}")
        self._check_target(to)
        self._check_uses([c.alias for c in children])
        return self._t(to, {"kind": "spawn", "label": label, "children": [c.item() for c in children]}, consume)

    def join(self, cond: Cond, *, to: str, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(to)
        if not self.joinable(cond):
            raise TransitionError("the join's condition does not hold on this run's snapshot (check ctx.joinable first)")
        return self._t(to, {"kind": "join", "cond": cond.wire()}, consume)

    def cancel(self, sel: Any, *, to: str, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(to)
        return self._t(to, {"kind": "cancel", "sel": selection(sel).wire()}, consume)

    def signal(self, sel: Any, sig: str, *, to: str, consume: Iterable[Any] | None = None) -> Transition:
        if sig not in ("STOP", "CONT", "TERM", "KILL"):
            raise TransitionError("a signal is STOP, CONT, TERM or KILL")
        self._check_target(to)
        return self._t(to, {"kind": "signal", "sel": selection(sel).wire(), "sig": sig}, consume)

    def drop(self, sel: Any, *, to: str, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(to)
        return self._t(to, {"kind": "drop", "sel": selection(sel).wire()}, consume)

    def finish(self, result: Any = None, *, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(FINISH)
        return self._t(FINISH, {"kind": "finish", "result": result}, consume)

    def fail(self, error: Any = None, *, consume: Iterable[Any] | None = None) -> Transition:
        self._check_target(FAIL)
        return self._t(FAIL, {"kind": "fail", "error": error}, consume)

    def pending(self) -> Transition:
        return Transition({"kind": "pending"})


def _inline(v: Any) -> Any:
    if isinstance(v, dict) and "inline" in v:
        return v["inline"]
    return None


__all__ = ["Context", "PromiseView", "Promises", "Transition", "TransitionError"]
