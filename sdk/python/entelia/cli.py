"""`entelia`: workers, the standalone runtime, the engine binary, and the management API.

    entelia [--url URL] worker --agents mypkg.agents --effects mypkg.effects
    entelia runtime --config runtime.yaml
    entelia engine install [--server] | path | serve ARGS...
    entelia run AGENT --input '{"a": 1}' [--wait]
    entelia runs | status RUN | promises RUN | tasks | answer RUN INVOCATION VALUE
    entelia signal RUN SIGNAL [--agent A] [--message JSON] | decide RUN INVOCATION ok|fail [VALUE]
    entelia publish mypkg.agents | compile mypkg.agents:Name
    entelia agents | effects | workers | capabilities

The engine URL comes from --url, then $ENTELIA_URL, then http://127.0.0.1:8080; the token from
--token, then $ENTELIA_TOKEN.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import inspect
import json
import os
import sys
from typing import Any

from .agent import Agent
from .client import ApiError, Client
from .effect import definition_of


def load(spec: str, *, agents: bool) -> list[Any]:
    """The agents (Agent subclasses with a name) or effects (@effect functions) of a module, or the
    named objects of `module:Name,Other`."""
    module_name, _, names = spec.partition(":")
    module = importlib.import_module(module_name)
    if names:
        return [getattr(module, n) for n in names.split(",")]
    found = []
    for value in vars(module).values():
        is_agent = inspect.isclass(value) and issubclass(value, Agent) and value is not Agent
        if (
            agents
            and is_agent
            and getattr(value, "name", None)
            and value.__module__ == module.__name__
        ):
            found.append(value)
        if not agents and hasattr(value, "__entelia_effect__"):
            found.append(value)
    return found


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False) if not isinstance(value, str) else value)


def _value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="entelia", description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", default=os.environ.get("ENTELIA_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    w = sub.add_parser("worker", help="run agents and serve effects for an engine")
    w.add_argument("--agents", action="append", default=[], help="module or module:Name,Other")
    w.add_argument("--effects", action="append", default=[], help="module or module:name,other")
    w.add_argument("--steps", type=int, default=4, help="states run at once")
    w.add_argument("--invocations", type=int, default=16, help="effects run at once")
    w.add_argument("--path", action="append", default=[], help="add to sys.path first")
    w.add_argument("--worker-id", default=None, help="how the engine and the app name this worker")
    w.add_argument("--mcp", default=None, help="a YAML file of MCP servers whose tools to serve")

    r = sub.add_parser("runtime", help="run a standalone deployment (engine and workers)")
    r.add_argument("--config", default="runtime.yaml")

    e = sub.add_parser("engine", help="the engine binary")
    e.add_argument("action", choices=["install", "path", "serve"])
    e.add_argument("--server", action="store_true", help="the server build (PostgreSQL, S3)")
    e.add_argument("rest", nargs=argparse.REMAINDER)

    run = sub.add_parser("run", help="start a run")
    run.add_argument("agent")
    run.add_argument("--input", default="{}")
    run.add_argument("--run", default=None)
    run.add_argument("--wait", action="store_true")
    run.add_argument("--timeout", type=float, default=600)

    sub.add_parser("runs")
    for name in ("status", "promises"):
        sub.add_parser(name).add_argument("run")
    sub.add_parser("tasks")
    a = sub.add_parser("answer")
    a.add_argument("run")
    a.add_argument("invocation")
    a.add_argument("value")
    d = sub.add_parser("decide")
    d.add_argument("run")
    d.add_argument("invocation")
    d.add_argument("outcome", choices=["ok", "fail"])
    d.add_argument("value", nargs="?")
    s = sub.add_parser("signal")
    s.add_argument("run")
    s.add_argument("signal", choices=["STOP", "CONT", "TERM", "KILL", "USR"])
    s.add_argument("--agent", default=None)
    s.add_argument("--message", default=None)
    for name in ("publish", "compile"):
        sub.add_parser(name).add_argument("spec", help="module or module:Name (agents and effects)")
    for name in ("agents", "effects", "workers", "capabilities"):
        sub.add_parser(name)

    args = parser.parse_args(argv)

    if args.command == "worker":
        from .worker import Worker

        sys.path[:0] = [*(os.path.abspath(p) for p in args.path), os.getcwd()]
        agents = [a for spec in args.agents for a in load(spec, agents=True)]
        effects = [f for spec in args.effects for f in load(spec, agents=False)]
        if not agents and not effects and not args.mcp:
            parser.error("a worker serves --agents, --effects (or --mcp), or both")

        async def serve() -> None:
            async with contextlib.AsyncExitStack() as stack:
                served = list(effects)
                if args.mcp:
                    import yaml

                    from .effects.mcp import McpEffects

                    with open(args.mcp) as f:
                        servers = yaml.safe_load(f) or {}
                    served += (await stack.enter_async_context(McpEffects(servers))).effects
                worker = Worker(args.url, agents=agents, effects=served, token=args.token, worker_id=args.worker_id,
                                steps=args.steps, invocations=args.invocations)  # fmt: skip
                print(
                    f"entelia worker: {len(agents)} agents, {len(served)} effects -> {args.url}",
                    flush=True,
                )
                await worker.run()

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve())
        return 0
    if args.command == "runtime":
        from .runtime import RuntimeManager

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(RuntimeManager.from_file(args.config).run())
        return 0
    if args.command == "engine":
        from . import engine

        if args.action == "install":
            print(engine.install(build="server" if args.server else "standalone"))
        elif args.action == "path":
            print(engine.find())
        else:
            binary = str(engine.find())
            os.execv(binary, [binary, "serve", *args.rest])
        return 0

    client = Client(args.url, token=args.token)
    try:
        if args.command == "run":
            started = client.start(args.agent, json.loads(args.input), run=args.run)
            _print(client.wait(started["run"], args.timeout) if args.wait else started)
        elif args.command == "runs":
            _print(client.runs())
        elif args.command == "status":
            _print(client.run(args.run))
        elif args.command == "promises":
            _print(client.promises(args.run))
        elif args.command == "tasks":
            _print(client.tasks())
        elif args.command == "answer":
            _print(client.answer(args.run, args.invocation, _value(args.value)))
        elif args.command == "decide":
            _print(client.decide(args.run, args.invocation, args.outcome, _value(args.value) if args.value else None))
        elif args.command == "signal":
            message = _value(args.message) if args.message else None
            _print(client.signal(args.run, args.signal, agent=args.agent, message=message))
        elif args.command in ("publish", "compile"):
            sys.path.insert(0, os.getcwd())
            found = {id(x): x for x in [*load(args.spec, agents=True), *load(args.spec, agents=False)]}.values()
            defs = [x.definition() if inspect.isclass(x) else definition_of(x).definition() for x in found]
            if args.command == "publish":
                _print(client.publish(*defs))
            else:
                _print([client.compile(d) for d in defs])
        else:
            _print(getattr(client, args.command)())
    except ApiError as exc:
        print(f"entelia: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
