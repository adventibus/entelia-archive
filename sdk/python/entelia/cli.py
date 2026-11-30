"""`entelia`: workers, the standalone runtime, the engine binary, and the management API.

    entelia worker --url URL --agents mypkg.agents --effects mypkg.effects [--ipc]
    entelia runtime --config runtime.yaml
    entelia engine install [--server] | path | serve ARGS...
    entelia run AGENT --input '{"a": 1}' [--wait]
    entelia runs | status RUN | questions [RUN] | answer QUESTION VALUE | signal RUN SIGNAL
    entelia agents | effects | workers | capabilities | metrics
    entelia token add NAME --scope read | --worker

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
    w.add_argument("--concurrency", type=int, default=4)
    w.add_argument("--listen", default="127.0.0.1:0", help="data-plane address for effects")
    w.add_argument("--advertise", default=None, help="the data-plane URL agents reach")
    w.add_argument(
        "--ipc", nargs="?", const=True, default=None, help="serve effects on a Unix socket"
    )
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
    st = sub.add_parser("status")
    st.add_argument("run")
    q = sub.add_parser("questions")
    q.add_argument("run", nargs="?")
    a = sub.add_parser("answer")
    a.add_argument("question")
    a.add_argument("value")
    s = sub.add_parser("signal")
    s.add_argument("run")
    s.add_argument("signal")
    s.add_argument("--message", default=None)
    for name in ("agents", "effects", "workers", "capabilities", "metrics"):
        sub.add_parser(name)
    t = sub.add_parser("token")
    t.add_argument("action", choices=["add", "list", "revoke"])
    t.add_argument("name", nargs="?")
    t.add_argument("--scope", action="append", default=[])
    t.add_argument("--worker", action="store_true")
    t.add_argument("--prefix", default=None)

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
                                concurrency=args.concurrency, listen=args.listen,
                                advertise=args.advertise, ipc=args.ipc)  # fmt: skip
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
        elif args.command == "questions":
            _print(client.questions(args.run))
        elif args.command == "answer":
            client.answer(args.question, _value(args.value))
        elif args.command == "signal":
            client.signal(
                args.run, args.signal, message=_value(args.message) if args.message else None
            )
        elif args.command == "token":
            if args.action == "add":
                _print(
                    client.add_token(args.name, args.scope, worker=args.worker, prefix=args.prefix)
                )
            elif args.action == "list":
                _print(client.tokens())
            else:
                client.revoke_token(args.name)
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
