"""`LlmAgent`: a model that works by calling effects and agents as tools (extra `agent-llm`).

    class Researcher(LlmAgent):
        name = "research-assistant"
        version = "1.0.0"
        tools = ["search:query", "workspace:write"]     # effects offered to the model
        agents = ["summarizer"]                          # agents offered to the model (as children)
        instructions = "You research a topic and write notes/summary.md."
        model = "openai/gpt-oss-20b"                     # or $ENTELIA_LLM_MODEL
        max_turns = 12
        turn_timeout = 120                               # seconds; None waits for every call

    run input: {"task": "...", "messages": [...]?}  ->  result: {"answer", "turns", "usage"}

Every model turn and every tool call is a durable step (docs/plans/0.0.5.md §4):

    think  --emit llm call-->  reply  --join-->  act  --emit effect calls (+ turn timer)-->  [launch
    --spawn agent calls-->]  observe  --join-->  think;   reply --join--> answer --finish

- `think` takes messages sent to the agent (`USR` signals) into the conversation, and late tool
  results (below), then asks the model: one `llm:generate` invocation per turn.
- `act` starts the calls the model chose, at most `max_calls` of each tool per turn: effects in one
  `emit` (with the turn timer), agents in one `spawn` after it (a transition carries one action).
- `observe` waits (pending) until every call resolved, or the turn timer fires: then the model gets
  each resolved result, and a placeholder for each call still running, and the turn goes on. A
  late result is given to the model once, as a message, when it arrives (`.unjoined()` of the calls
  left running, joined in `think`).

Results are matched to calls by promise id (`<agent>/<step>.<n>`, issued in list order). The
conversation lives in the context, which the engine limits to 64 KiB: a run whose conversation
outgrows it faults with that reason (tool results are cut to `max_tool_result` characters).
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

from ..agent import FAIL, FINISH, Agent, agent_ref, effect_ref, state, timer
from ..conditions import All, Selection
from ..effects.llm import tool_name

GENERATE = "llm:generate"
WAIT = "entelia__wait"  # offered while calls run late: wait for them (or a message) without a model turn
CONTEXT_BUDGET = 48_000  # bytes of conversation kept in the context (the engine's limit is 64 KiB)


def _content(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + f"... ({len(text) - limit} more characters)"
    return text


class LlmAgent(Agent):
    tools: ClassVar[list[str]] = []
    agents: ClassVar[list[str]] = []
    instructions: ClassVar[str] = "You are a careful assistant. Use the tools when they help."
    skills: ClassVar[dict[str, str]] = {}
    model: ClassVar[str | None] = None
    temperature: ClassVar[float | None] = None
    max_turns: ClassVar[int] = 12
    max_calls: ClassVar[int] = 8
    turn_timeout: ClassVar[float | None] = None
    max_tool_result: ClassVar[int] = 4000
    input_schema = {
        "type": "object",
        "properties": {"task": {"type": "string"}, "messages": {"type": "array"}},
    }

    llm = effect_ref(GENERATE, "^1")

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # every tool is an import: effects started by `act`, agents by `launch`
        effects, children = {}, {}
        for t in cls.tools:
            ref = effect_ref(t)
            ref.__set_name__(cls, tool_name(t))
            setattr(cls, tool_name(t), ref)
            effects[tool_name(t)] = cls.max_calls
        for a in cls.agents:
            ref = agent_ref(a)
            ref.__set_name__(cls, tool_name(a))
            setattr(cls, tool_name(a), ref)
            children[tool_name(a)] = cls.max_calls

        @state(to=["observe", "launch", "think", "waiting"], uses=effects)
        def act(self, ctx):
            return LlmAgent._act(self, ctx)

        @state(to=["observe"], uses=children)
        def launch(self, ctx):
            return LlmAgent._launch(self, ctx)

        cls.act, cls.launch = act, launch

    # ---- the prompt -------------------------------------------------------------------------
    @classmethod
    def system(cls) -> str:
        parts = [cls.instructions.strip()]
        for name, text in cls.skills.items():
            parts.append(f"## Skill: {name}\n{text.strip()}")
        return "\n\n".join(parts)

    @classmethod
    def offered(cls, imports: dict[str, Any], waiting: bool = False) -> list[dict[str, Any]]:
        """The tools, as the model sees them, from the definitions the run linked; while calls run
        late, also `entelia__wait`."""
        found = []
        if waiting:
            found.append({"type": "function", "function": {
                "name": WAIT, "description": "Wait until a tool call still running returns, or a message arrives, "
                                             "without answering yet.", "parameters": {"type": "object", "properties": {}}}})  # fmt: skip
        for name in [*cls.tools, *cls.agents]:
            spec = imports.get(tool_name(name)) or {}
            found.append({"type": "function", "function": {
                "name": tool_name(name), "description": spec.get("description") or name,
                "parameters": spec.get("input_schema") or {"type": "object"}}})  # fmt: skip
        return found

    # ---- the loop ---------------------------------------------------------------------------
    @state(start=True, to=["reply", "think", FINISH], uses={llm: 1})
    def think(self, ctx):
        data = ctx.data
        if "messages" not in data:
            given = list(ctx.input.get("messages") or [])
            if ctx.input.get("task"):
                given.append({"role": "user", "content": ctx.input["task"]})
            data.update(messages=[{"role": "system", "content": self.system()}, *given], turns=0, usage={},
                        calls={}, late={})  # fmt: skip
        for m in ctx.messages:  # messages sent to the agent join the conversation, once
            body = m["body"]
            data["messages"].append({"role": "user", "content": body if isinstance(body, str) else json.dumps(body)})
        # late results of calls left running in an earlier turn: given once, then joined
        late = ctx.promises("tools", ids=list(data["late"])).unjoined().resolved()
        if late:
            for p in late:
                call = data["late"].pop(p.id)
                data["messages"].append({"role": "user", "content": f"[late result of tool call {call}] "
                                         + _content(p.value if p.ok else {"error": p.error, "status": p.status}, self.max_tool_result)})  # fmt: skip
            return ctx.join(All(late), to="think", consume=ctx.messages)
        if ctx.promises("turn").joined_():  # earlier turns are in the conversation: drop them (bounded snapshots)
            return ctx.drop(Selection("turn", joined="joined"), to="think", consume=ctx.messages)
        if data["turns"] >= self.max_turns:
            return self._end(ctx, FINISH, {"answer": None, "stopped": "max_turns", "turns": data["turns"], "usage": data["usage"]})
        if len(json.dumps(data["messages"])) > CONTEXT_BUDGET:
            return self._end(ctx, FAIL, {"stage": "context", "reason": f"the conversation is above {CONTEXT_BUDGET} bytes"})
        args: dict[str, Any] = {"messages": data["messages"]}
        tools = self.offered(ctx.imports, waiting=bool(data["late"]))
        if tools:
            args["tools"] = tools
        if self.model:
            args["model"] = self.model
        if self.temperature is not None:
            args["temperature"] = self.temperature
        return ctx.emit(self.llm(**args), label="turn", to="reply", consume=ctx.messages)

    @state(to=["act", "answer", "end", FAIL])
    def reply(self, ctx):
        turn = ctx.promises("turn").unjoined()
        if not turn.all_resolved:
            return ctx.pending()
        p = turn[-1]
        if not p.ok:
            return self._end(ctx, FAIL, {"stage": "model", "status": p.status, "error": p.error})
        reply = p.value or {}
        data = ctx.data
        data["turns"] += 1
        for k, v in (reply.get("usage") or {}).items():
            if isinstance(v, int | float):
                data["usage"][k] = data["usage"].get(k, 0) + v
        message: dict[str, Any] = {"role": "assistant", "content": reply.get("content")}
        calls = reply.get("tool_calls") or []
        if calls:
            message["tool_calls"] = [
                {"id": c.get("id") or f"t{data['turns']}-{n}", "type": "function",
                 "function": {"name": c["name"], "arguments": json.dumps(c.get("arguments") or {})}}
                for n, c in enumerate(calls)
            ]  # fmt: skip
        data["messages"].append(message)
        return ctx.join(All(turn), to="act" if calls else "answer")

    @state(to=["end", FINISH])
    def answer(self, ctx):
        d = ctx.data
        return self._end(ctx, FINISH, {"answer": d["messages"][-1].get("content"), "turns": d["turns"], "usage": d["usage"]})

    def _end(self, ctx, how: str, payload: Any):
        """Finish or fail. Calls still running late are cancelled first: an agent's end waits for
        everything it owns, and nobody would take their results any more."""
        late = list(ctx.data.get("late") or {})
        if late:
            ctx.data.update(late={}, ending=[how, payload])
            return ctx.cancel(ctx.promises("tools", ids=late), to="end", consume=ctx.messages)
        return ctx.finish(payload, consume=ctx.messages) if how == FINISH else ctx.fail(payload, consume=ctx.messages)

    @state(to=[FINISH, FAIL])
    def end(self, ctx):
        how, payload = ctx.data["ending"]
        return ctx.finish(payload) if how == FINISH else ctx.fail(payload)

    @state(to=["think"])
    def waiting(self, ctx):
        """The model chose to wait: run again when a late call returns or a message arrives."""
        late = ctx.promises("tools", ids=list(ctx.data["late"])).resolved()
        return ctx.go("think") if late or ctx.messages or not ctx.data["late"] else ctx.pending()

    def _act(self, ctx):
        data = ctx.data
        effects = {tool_name(t) for t in self.tools}
        agents = {tool_name(a) for a in self.agents}
        calls, children, used, wait = [], [], {}, False
        for call in data["messages"][-1].get("tool_calls") or []:
            fn = call["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = None
            error = None
            if fn["name"] == WAIT:
                wait = True
                data["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"status": "waiting"})})
                continue
            if fn["name"] not in effects | agents:
                error = f"no tool {fn['name']}"
            elif not isinstance(args, dict):
                error = "the arguments are not a JSON object"
            elif used.get(fn["name"], 0) >= self.max_calls:
                error = f"at most {self.max_calls} calls of {fn['name']} per turn"
            if error:
                data["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"error": error})})
                continue
            used[fn["name"]] = used.get(fn["name"], 0) + 1
            (calls if fn["name"] in effects else children).append((call["id"], fn["name"], args))
        data["calls"] = {}
        data["children"] = [[c, n, a] for c, n, a in children]
        items = [getattr(type(self), n)(**a) for _, n, a in calls]
        if self.turn_timeout and (calls or children):
            items.append(timer(self.turn_timeout))
        # ids are issued in list order: <agent>/<step>.<n>, n from 1
        for i, (call_id, _, _) in enumerate(calls):
            data["calls"][f"{ctx.agent}/{ctx.step}.{i + 1}"] = call_id
        if self.turn_timeout and (calls or children):
            data["deadline"] = f"{ctx.agent}/{ctx.step}.{len(items)}"
        if not items:
            if children:
                return ctx.go("launch")
            return ctx.go("waiting" if wait and data["late"] else "think")
        return ctx.emit(items, label="tools", to="launch" if children else "observe")

    def _launch(self, ctx):
        data = ctx.data
        children = data.pop("children")
        for i, (call_id, _, _) in enumerate(children):
            data["calls"][f"{ctx.agent}/{ctx.step}.{i + 1}"] = call_id
        return ctx.spawn([getattr(type(self), n)(**a) for _, n, a in children], label="tools", to="observe")

    @state(to=["think"])
    def observe(self, ctx):
        data = ctx.data
        calls = ctx.promises("tools", ids=list(data["calls"]))
        deadline = data.get("deadline")
        timed_out = bool(deadline) and ctx.promises("tools", ids=[deadline]).all_resolved
        if not calls.all_resolved and not timed_out:
            return ctx.pending()
        for pid, call_id in data["calls"].items():
            p = ctx.promises("tools", ids=[pid])[0]
            if p.resolved:
                content = _content(p.value if p.ok else {"error": p.error, "status": p.status}, self.max_tool_result)
            else:  # still running: the model goes on, and gets the result when it arrives
                content = json.dumps({"status": "running", "note": "the result will be given when it arrives"})
                data["late"][pid] = call_id
            data["messages"].append({"role": "tool", "tool_call_id": call_id, "content": content})
        data["calls"], data["deadline"] = {}, None
        taken = calls.resolved()
        if deadline:
            taken = ctx.promises("tools", ids=[*taken.ids, deadline]).resolved()
        if not taken:
            return ctx.go("think")
        return ctx.join(All(taken), to="think")

    # the base class has no tools
    @state(to=["observe", "launch", "think", "waiting"])
    def act(self, ctx):
        return LlmAgent._act(self, ctx)

    @state(to=["observe"])
    def launch(self, ctx):
        return LlmAgent._launch(self, ctx)


__all__ = ["GENERATE", "LlmAgent"]
