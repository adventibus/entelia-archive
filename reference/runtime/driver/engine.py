"""The reference engine: a deterministic scheduler over the kernel oracle.

It decides which enabled step happens next; the kernel applies it with the verified guards. Agent contexts (S, D) and
environments (Core 𝓑: definition, config, bindings) live here and are journaled with the kernel commands, so a
simulated crash restores both from the journal. Agent-level discipline (core.md §8–10) is enforced here: only declared
handlers take events in at agents; undeclared events get the engine default; Ending agents take nothing new in.
"""
import copy, json
from kernel import Kernel, canon
from sdk import parent_of, ix_key, ProgramError


def key(x):
    return canon(x)


class CoreRefusal(Exception):
    """A Core guard refused a proposal: nothing is committed."""


class Engine:
    def __init__(self, registry):
        self.k = Kernel()
        self.registry = registry          # def key -> {"kind", "program"|"provider", "links", "config"}
        self.ctx, self.env = {}, {}       # exec key -> (state, data) / env
        self.cjournal = []                # (exec key, state, data, env|None) commits, journaled with the kernel's
        self.users = {}                   # user n -> User
        self.log, self.refusals = [], []
        self.done_natives = set()
        self._registry0 = dict(registry)
        self.mjournal = []
        self.core_init()
        for k, d in registry.items():                               # a default worker per native definition
            if d["kind"] == "native":
                self.core_register_worker("default:" + k, [d.get("implHash", k)])

    # ---------------------------------------------------------------- state
    def dump(self):
        return self.k.dump()

    def execs(self):
        return {key(e["id"]["exec"]): e for e in self.dump()["execs"]}

    def _commit_ctx(self, xk, state, data, env=None):
        self.ctx[xk] = (state, copy.deepcopy(data))
        if env is not None:
            self.env[xk] = env
        self.cjournal.append((xk, state, copy.deepcopy(data), env))

    def crash(self):
        """Engine crash: the kernel and the contexts are rebuilt from the journal; nothing in flight survives."""
        self.k.crash()
        self.ctx, self.env = {}, {}
        for xk, s, d, env in self.cjournal:
            self.ctx[xk] = (s, copy.deepcopy(d))
            if env is not None:
                self.env[xk] = env
        snap = self.mjournal[-1][2]                                # the Core metadata, from its last committed entry
        for k, v in snap.items():
            setattr(self, k, dict(v) if k == "registry" else copy.deepcopy(v))
        self.log.append(("crash",))

    # ---------------------------------------------------------------- outside principals
    def join(self, n, user):
        assert self.k.call({"cmd": "join", "user": n})
        self.users[n] = user

    def user_req(self, n, req):
        ok = self.k.call({"cmd": "req", "actor": {"user": n}, "req": req})
        self.log.append(("user", n, req["op"], ok))
        return ok

    def create(self, n, defkey, args, caps, binds, scope, config=None):
        """Core `create` by a user (Lean `CoreStep.create`): spawn with its environment, atomically. Capabilities,
        bindings and scope are stated, never implied; every guard is checked before anything commits."""
        before = set(self.execs())
        if not self.published.get(defkey):
            raise CoreRefusal(f"{defkey} is not published")
        if not all(c in self.ucaps.get(n, []) for c in caps):
            raise CoreRefusal(f"capabilities {list(caps)} beyond user {n}'s {self.ucaps.get(n, [])}")
        intent = canon({"def": defkey, "args": args, "caps": list(caps), "config": config or {}})
        nxt = [u for u in self.dump()["users"] if u["user"] == n][0]["next"]
        y = {"user": n, "path": [nxt]}
        env = self._child_env(y, json.loads(intent), self.registry[defkey]["kind"],
                              root={"binds": dict(binds), "scope": list(scope)})               # guards first
        self._root_env[key(y)] = env
        if not self.user_req(n, {"op": "spawn", "kind": self.registry[defkey]["kind"], "intent": intent}):
            self._root_env.pop(key(y), None)
            raise CoreRefusal(f"user {n} cannot spawn")
        self._init_children(before)
        return [json.loads(k) for k in set(self.execs()) - before][0]

    def _init_children(self, before):
        for xk, e in self.execs().items():
            if xk in before or xk in self.env:
                continue
            intent = json.loads(e["intent"])
            env = self._root_env.pop(xk, None) or self._child_env(e["id"]["exec"], intent, e["kind"])
            d = self.registry[intent["def"]]
            if e["kind"] == "agent":
                prog = d["program"]
                self._commit_ctx(xk, prog.initial_state, prog.init(env, intent.get("args")), env)
            else:
                self.env[xk] = env
                self.cjournal.append((xk, None, None, env))

    def _preview_children(self, x, nxt, reqs):
        """The environments of the executions a batch would create, built from the proposal alone (their ids are
        predicted from `next`, M3): raises `CoreRefusal` if any Core guard fails. Pure: changes nothing."""
        n = nxt
        for q in reqs:
            if q["op"] == "spawn":
                y = {"user": x["user"], "path": x["path"] + [n]}
                self._child_env(y, json.loads(q["intent"]), q["kind"])
            if q["op"] in ("ask", "spawn", "send", "grant", "forward", "resolve", "emit", "withdraw"):
                n += 1

    def _link_ok(self, d, links, scope, caps):
        """Lean `LinkOK`: every import bound (once: `links` is a map) to a registered, published definition with the
        required interface, in scope; every binding for a declared import or slot, to a registered definition whose
        requirements are within `caps`, in scope; a slot bound to at most its cardinality."""
        imports, slots = d.get("imports", {}), d.get("slots", {})
        for imp, req in imports.items():
            t = links.get(imp)
            if t is None or t not in self.registry or not self.published.get(t) or self.hist[t][0] != req or t not in scope:
                raise CoreRefusal(f"import {imp} not bound to a published definition with interface {req} in scope")
        for name, t in links.items():
            if name not in imports and name not in slots:
                raise CoreRefusal(f"binding {name} is neither an import nor a slot")
            if t not in self.registry or t not in scope:
                raise CoreRefusal(f"link {name} -> {t}")
            if not all(r in caps for r in self.registry[t].get("requires", [])):
                raise CoreRefusal(f"link {name} beyond caps")
        for name, m in slots.items():
            if (1 if name in links else 0) > m:
                raise CoreRefusal(f"slot {name} bound beyond its cardinality {m}")

    def _child_env(self, y, intent, kind=None, root=None):
        """The Core's creation rule (Lean `childEnv`, `LinkOK`), executed: a root takes the definition's links and the
        requested capabilities; a child must be bound by its parent and in its scope, its capabilities are the
        parent's narrowed to the request and must cover the definition's requirements, its data access is within the
        parent's. A violation is an error: the Core refuses such a creation."""
        if not all(f in intent for f in ("def", "caps", "config")):
            raise CoreRefusal("an intent states def, caps and config")             # Lean `keyOf`: all three required
        k = intent["def"]
        if k not in self.registry:
            raise CoreRefusal(f"{k} is not registered")
        d = self.registry[k]
        if kind is not None and kind != d["kind"]:
            raise CoreRefusal(f"spawn kind {kind} does not match {k}'s kind {d['kind']}")   # 4.1
        req_caps = intent["caps"]
        parent = y["path"][:-1]
        if parent:
            pe = self.env[key({"user": y["user"], "path": parent})]
            if not (k in pe["bindings"].values()):
                raise CoreRefusal(f"{k} is not bound by its parent")
            if not (k in pe["scope"]):
                raise CoreRefusal(f"{k} is outside the parent's scope")
            caps = [c for c in pe["caps"] if c in req_caps]                    # narrowed to the request
            data = [z for z in d.get("data", []) if z in pe["data"]]
            scope = pe["scope"]
        else:
            caps = list(req_caps)
            data = list(d.get("data", []))
            scope = root["scope"]
        if not (all(r in caps for r in d.get("requires", []))):
            raise CoreRefusal(f"{k} requires {d.get('requires')} beyond {caps}")
        cfg = {**d.get("config", {}), **intent["config"]}
        if not all(c in d.get("schema", []) for c in cfg):                  # Lean `ConfigOK`: schema keys only
            raise CoreRefusal(f"configuration {sorted(cfg)} outside {k}'s schema {d.get('schema', [])}")
        links = root["binds"] if not parent else dict(d.get("links", {}))   # a root's bindings are create's
        self._link_ok(d, links, scope, caps)
        return {"def": k, "config": cfg, "bindings": links,
                "caps": caps, "scope": scope, "data": data,
                "registry": {kk: {"kind": v["kind"]} for kk, v in self.registry.items()}}

    # ---------------------------------------------------------------- Core metadata operations (Lean `CoreStep`)
    # Each method applies the rule's guard exactly as in formal/lean/Entelia/Core/Core.lean and returns whether the
    # step was taken; refused steps change nothing.
    def _journaled(name):
        """A Core metadata operation that is journaled when it succeeds, and replayed after a crash."""
        def deco(f):
            def g(self, *args):
                ok = f(self, *args)
                if ok:                                             # journal the committed metadata state
                    self.mjournal.append((name, args, self._meta()))
                return ok
            return g
        return deco

    META = ("registry", "hist", "published", "ucaps", "workers", "assign", "epoch", "grants", "objects", "holders")

    def _meta(self):
        """A snapshot; the registry's entries hold providers (the outside world), so they are shared, not copied."""
        return {k: (dict(getattr(self, k)) if k == "registry" else copy.deepcopy(getattr(self, k))) for k in self.META}

    def core_init(self):
        self.hist = {k: (d.get("defHash", k), d.get("implHash", k)) for k, d in self.registry.items()}
        self.published = {k: True for k in self.registry}
        self.ucaps, self._root_env = {}, {}
        self.workers, self.assign, self.epoch, self.grants, self.objects, self.holders = {}, {}, 0, [], {}, []

    @_journaled("core_register")
    def core_register(self, k, d):
        h = (d.get("defHash", k), d.get("implHash", k))
        if k in self.hist and self.hist[k] != h:
            return False                                           # C1: a key never changes meaning
        self.registry[k], self.hist[k], self.published[k] = d, h, True
        return True

    @_journaled("core_deprecate")
    def core_deprecate(self, k):
        self.published[k] = False
        return True

    @_journaled("core_grant_user")
    def core_grant_user(self, n, caps):
        self.ucaps[n] = list(caps)
        return True

    @_journaled("core_retire")
    def core_retire(self, k):
        if any(e.get("def") == k or k in e.get("bindings", {}).values() for e in self.env.values()):
            return False                                           # still in use
        self.registry.pop(k, None); self.published[k] = False
        return True

    @_journaled("core_register_worker")
    def core_register_worker(self, w, offers):
        if w in self.workers:
            return False
        self.workers[w] = list(offers)
        return True

    @_journaled("core_assign")
    def core_assign(self, x, w):
        e, xk = self.env.get(key(x)), key(x)
        ex = self.execs().get(xk)
        if not (e and w in self.workers and self.registry[e["def"]].get("implHash", e["def"]) in self.workers[w]
                and ex and ex["kind"] == "native" and ex["life"] == "active"):
            return False                                           # C7: exact implementation, live native
        self.epoch += 1
        self.assign[xk] = (w, self.epoch)
        self.grants = [g for g in self.grants if g["exec"] != xk]  # the previous instance's grants are revoked
        return True

    @_journaled("core_grant")
    def core_grant(self, x, w, ep, pre, mode):
        xk, e = key(x), self.env.get(key(x))
        ex = self.execs().get(xk)
        if self.assign.get(xk) != (w, ep) or not e or [pre, mode] not in [list(z) for z in e.get("data", [])] \
                or not ex or not (ex["life"] == "active" or ex["life"] == "stopped"):
            return False
        self.grants.append({"exec": xk, "worker": w, "epoch": ep, "pre": pre, "mode": mode})
        return True

    @_journaled("core_publish")
    def core_publish(self, o, h):
        if o in self.objects:
            return False
        self.objects[o] = h
        return True

    @_journaled("core_reference")
    def core_reference(self, o, holder):
        if o not in self.objects:
            return False
        self.holders.append((o, holder))
        return True

    @_journaled("core_release")
    def core_release(self, o, holder):
        if (o, holder) not in self.holders:
            return False
        self.holders.remove((o, holder))
        return True

    @_journaled("core_gc")
    def core_gc(self, o):
        if any(oo == o for oo, _ in self.holders):
            return False                                           # an object with a holder is never collected
        self.objects.pop(o, None)
        return True

    # ---------------------------------------------------------------- views
    def view(self, e):
        b = e["box"]
        return {"id": e["id"]["exec"], "life": e["life"], "next": e["next"], "pin": b["pin"], "pout": b["pout"],
                "rights": e["rights"]}

    # ---------------------------------------------------------------- one scheduling round
    def step(self):
        return (self._engine_events() or self._agent_intake() or self._agent_transitions() or self._finish()
                or self._natives() or self._users())

    def run(self, limit=2000):
        n = 0
        while self.step():
            n += 1
            assert n < limit, "no quiescence"
        return n

    def _principals(self, st):
        for e in st["execs"]:
            yield {"exec": e["id"]["exec"]}, e["box"], e
        for u in st["users"]:
            yield {"user": u["user"]}, u["box"], None

    def _engine_events(self):
        st = self.dump()
        for p, box, e in self._principals(st):
            if box is None:
                continue
            for ev in box["inbox"]:
                k = ev["kind"]
                if isinstance(k, dict) and "completion" in k:
                    if self.k.call({"cmd": "reflect", "at": p, "event": ev["id"]}):
                        self.log.append(("reflect", p, ev["about"]))
                        return True
                if k == "observation":
                    if self.k.call({"cmd": "observe", "at": p, "event": ev["id"]}) or \
                       self.k.call({"cmd": "ignore", "at": p, "event": ev["id"]}):
                        return True
                if isinstance(k, dict) and "control" in k and "exec" in p:
                    if self.k.call({"cmd": "control", "exec": p["exec"], "event": ev["id"]}) or \
                       self.k.call({"cmd": "ignore", "at": p, "event": ev["id"]}):
                        self.log.append(("control", p, k["control"]))
                        return True
        return False

    def _default(self, p, ev):
        """The engine default for an event an agent does not take in (core.md §9)."""
        if ev["ref"] is not None:
            par = parent_of(p["exec"])
            if self.k.call({"cmd": "forwardQ", "at": p, "event": ev["id"], "to": par}):
                self.log.append(("default-forward", p, par))
                return True
            return self.k.call({"cmd": "resolveQ", "at": p, "event": ev["id"], "outcome": "failed"})
        return self.k.call({"cmd": "ignore", "at": p, "event": ev["id"]})

    def _agent_intake(self):
        st = self.dump()
        for e in st["execs"]:
            xk = key(e["id"]["exec"])
            if e["kind"] != "agent" or xk not in self.ctx or e["box"] is None:
                continue
            p = {"exec": e["id"]["exec"]}
            prog = self.registry[self.env[xk]["def"]]["program"]
            for ev in e["box"]["inbox"]:
                if ev["kind"] != "message":
                    continue
                body = json.loads(ev["body"]) if ev["body"] else None
                if e["life"] == "active" and prog.declares(body):
                    s, d = self.ctx[xk]
                    r = prog.handle(self.view(e), self.env[xk], s, d, ev, body)
                    if r == "defer":
                        continue
                    _, to, data = r
                    if self.k.call({"cmd": "admit", "at": p, "event": ev["id"]}):
                        self._commit_ctx(xk, to, data)
                        self.log.append(("handle", e["id"]["exec"]["path"], body.get("type"), to))
                        return True
                elif e["life"] != "stopped":
                    if self._default(p, ev):
                        return True
        return False

    def _agent_transitions(self):
        for xk, e in self.execs().items():
            if e["kind"] != "agent" or xk not in self.ctx:
                continue
            if not (e["life"] == "active" or (isinstance(e["life"], dict) and "ending" in e["life"])):
                continue
            prog = self.registry[self.env[xk]["def"]]["program"]
            s, d = self.ctx[xk]
            r = prog.evaluate(self.view(e), self.env[xk], s, d)
            if r is None:
                continue
            to, data, reqs = r
            before = set(self.execs())
            try:                                                   # every Core guard first: nothing is committed
                self._preview_children(e["id"]["exec"], e["next"], reqs)
            except CoreRefusal as why:
                self.refusals.append((e["id"]["exec"]["path"], s, reqs, str(why)))
                continue
            if self.k.call({"cmd": "batch", "exec": e["id"]["exec"], "reqs": reqs}):
                self._commit_ctx(xk, to, data)
                self.log.append(("commit", e["id"]["exec"]["path"], s, to, [q["op"] for q in reqs]))
                self._init_children(before)
                return True
            self.refusals.append((e["id"]["exec"]["path"], s, reqs))
        return False

    def _finish(self):
        for xk, e in self.execs().items():
            if isinstance(e["life"], dict) and "ending" in e["life"] and e["kind"] == "agent":
                prog = self.registry[self.env[xk]["def"]]["program"]
                v = prog.result(self.ctx[xk][1])
                cmd = {"cmd": "finish", "exec": e["id"]["exec"]}
                if v is not None:
                    cmd["value"] = canon(v)
                if self.k.call(cmd):
                    self.log.append(("finish", e["id"]["exec"]["path"], e["life"]["ending"]))
                    return True
        return False

    def _natives(self):
        for xk, e in self.execs().items():
            if e["kind"] != "native" or e["life"] != "active" or xk not in self.env:
                continue
            intent = json.loads(e["intent"])
            if xk not in self.assign and not self.core_assign(e["id"]["exec"], "default:" + intent["def"]):
                continue                                           # M2: a native acts only under an assignment
            prov = self.registry[intent["def"]]["provider"]
            acts = prov(intent["args"], self.view(e), self.env[xk])
            if acts is None:
                continue
            for a in acts:
                if a[0] == "end":
                    cmd = {"cmd": "nativeEnd", "exec": e["id"]["exec"], "outcome": a[1]}
                    if a[2] is not None:
                        cmd["value"] = canon(a[2])
                    assert self.k.call(cmd)
                    self.log.append(("native-end", intent["def"], a[1]))
                else:
                    # a native's request is an Act too: the environments of anything it creates are checked first
                    # (ChildrenOK), then the request commits, then the children receive their environments
                    cur = self.execs()[xk]
                    self._preview_children(e["id"]["exec"], cur["next"], [a[1]])
                    before = set(self.execs())
                    assert self.k.call({"cmd": "req", "actor": {"exec": e["id"]["exec"]}, "req": a[1]})
                    self._init_children(before)
            return True
        return False

    def _users(self):
        st = self.dump()
        for u in st["users"]:
            n = u["user"]
            if n in self.users and self.users[n].step(self, n, u):
                return True
        return False
