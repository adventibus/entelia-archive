import KernelCodec

/-!
# The Core oracle (production step 1b)

The audited Core (`formal/lean/Entelia/Core/Core.lean`) applied to a state held in memory: the Core's own definitions
(`childEnv`, `afterAct`, `afterCreate`, `afterRegister`, `afterAssign`, `restrictEnv`) and each `CoreStep` guard,
decided. `LinkOK`, `ConfigOK` and `ChildrenOK` are propositions; `linkOKb`, `configOKb` and `childrenOKb` decide them
and are proved sound below.

**What the kernel decides, and what the host decides.** An `Act` of an agent (`Commit`, `Handle`, `EngineDefault`,
`finish`) has two parts: the program's (`P.t`, `P.declared`, `R_t`, `AgentEnd`), evaluated by the host SDK on the
agent's view, and the system's (the agent's kind, its environment, its life, the request guards, the creation of
children). The oracle decides the system's part exactly and leaves the program's part to the host. Natives act only
under their assignment, users only as themselves, and every execution an `Act` creates gets its environment in the
same step, or the whole `Act` is refused (rejection atomicity).

The intent of an execution (`KeyOf`) is canonical JSON `{"def": k, "caps": [..], "config": [[key, value], ..]}`. All three
fields are required: a missing capability list is not read as "all of the parent's".
-/

open Lean Entelia.Model Entelia.Kernel Entelia.Core

namespace Entelia.CoreOracle

abbrev C := Core String String String
abbrev AS := AState String String String

/-! ## Intents -/

def natList (j : Json) : Option (List Nat) := do
  (← j.getArr?.toOption).toList.mapM (fun x => x.getNat?.toOption)

def pairList (j : Json) : Option (List (Nat × Nat)) := do
  (← j.getArr?.toOption).toList.mapM fun p => do
    match (← p.getArr?.toOption).toList with
    | [a, b] => pure (← a.getNat?.toOption, ← b.getNat?.toOption)
    | _ => none

def keyOf : KeyOf String := fun v => do
  let j ← (Json.parse v).toOption
  let k ← (j.getObjVal? "def").toOption >>= (·.getNat?.toOption)
  let caps ← (j.getObjVal? "caps").toOption >>= natList
  let cfg ← (j.getObjVal? "config").toOption >>= pairList
  pure (k, caps, cfg)

/-! ## Contexts and views (agent contexts are canonical JSON text: `S`, `D` = `String`) -/

def jExecId (x : ExecId) : Json := Json.mkObj [("user", x.user), ("path", toJson x.path)]

def jCtx (c : Ctx String String) : Json := Json.mkObj [("s", (c.s : Json)), ("d", (c.d : Json))]

def dCtx (j : Json) : Except String (Ctx String String) := do return ⟨← gStr j "s", ← gStr j "d"⟩

def jView (v : View String String String) : Json :=
  Json.mkObj [("id", jExecId v.id), ("life", jLife v.life), ("ctx", jCtx v.ctx),
    ("pin", Json.arr (v.pin.map jIx).toArray),
    ("pout", Json.arr (v.pout.map (fun x => Json.arr #[jIx x.1, jEStat x.2])).toArray),
    ("next", v.next), ("rights", Json.arr (v.rights.map (fun g => Json.arr #[jPrincipal g.1, jRight g.2])).toArray)]

/-- The host evaluated on exactly the current view (`Commit`/`Handle` use `a.view x`): a stale evaluation is refused. -/
def viewOK (a : AS) (x : ExecId) (j : Json) : Bool :=
  match a.view x with
  | some v => (jView v).compress == j.compress
  | none => false

/-! ## Deciders -/

def defOK (c : C) (k : Nat) (p : Def → Bool) : Bool :=
  match c.defs k with
  | some t => p t
  | none => false

def linkOKb (c : C) (d : Def) (binds : List (Nat × Nat)) (scope caps : List Nat) : Bool :=
  d.imports.all (fun ir => binds.any (fun b => b.1 == ir.1 && c.published b.2 &&
      defOK c b.2 (fun t => t.defHash == ir.2) && scope.contains b.2)) &&
  binds.all (fun b => (d.imports.any (·.1 == b.1) || d.slots.any (·.1 == b.1)) &&
      defOK c b.2 (fun t => t.requires.all (caps.contains ·)) && scope.contains b.2) &&
  binds.all (fun b => binds.all (fun b' => !(b.1 == b'.1 && d.imports.any (·.1 == b.1)) || b.2 == b'.2)) &&
  d.slots.all (fun s => decide ((binds.filter (·.1 == s.1)).length ≤ s.2))

def configOKb (d : Def) (cfg : List (Nat × Nat)) : Bool := cfg.all (fun kv => d.schema.contains kv.1)

def subb (a b : List Nat) : Bool := a.all (b.contains ·)

/-- every execution of `σ'` that `c` does not know is linked and configured -/
def childrenOKb (c : C) (σ' : Sys String) : Bool :=
  σ'.execs.all fun y => (c.st.sys.xi y).isSome || (σ'.xi y).isNone ||
    match childEnv keyOf c σ' y with
    | some e => defOK c e.key (fun d => linkOKb c d e.bindings e.scope e.caps && configOKb d e.config)
    | none => false

theorem defOK_some {c : C} {k : Nat} {p : Def → Bool} (h : defOK c k p = true) : ∃ t, c.defs k = some t ∧ p t = true := by
  unfold defOK at h
  split at h
  · exact ⟨_, by assumption, h⟩
  · cases h

theorem configOKb_sound {d : Def} {cfg : List (Nat × Nat)} (h : configOKb d cfg = true) : ConfigOK d cfg := by
  intro kv hm
  have := List.all_eq_true.mp h kv hm
  simpa using this

theorem subb_sound {a b : List Nat} (h : subb a b = true) : Sub a b := by
  intro z hz
  have := List.all_eq_true.mp h z hz
  simpa using this

theorem linkOKb_sound {c : C} {d : Def} {binds : List (Nat × Nat)} {scope caps : List Nat}
    (h : linkOKb c d binds scope caps = true) : LinkOK c d binds scope caps := by
  simp only [linkOKb, Bool.and_eq_true, List.all_eq_true] at h
  obtain ⟨⟨⟨h1, h2⟩, h3⟩, h4⟩ := h
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro i req hm
    obtain ⟨b, hb, hbt⟩ := List.any_eq_true.mp (h1 _ hm)
    simp only [Bool.and_eq_true, beq_iff_eq] at hbt
    obtain ⟨⟨⟨hi, hp⟩, hd⟩, hs⟩ := hbt
    obtain ⟨t, ht, hh⟩ := defOK_some hd
    refine ⟨b.2, t, ?_, ht, hp, by simpa using hh, by simpa using hs⟩
    simpa [← hi] using hb
  · intro i k hm
    have := h2 _ hm
    simp only [Bool.and_eq_true, Bool.or_eq_true, List.any_eq_true, beq_iff_eq] at this
    obtain ⟨⟨hd, hr⟩, hs⟩ := this
    obtain ⟨t, ht, hreq⟩ := defOK_some hr
    refine ⟨?_, ⟨t, ht, ?_⟩, by simpa using hs⟩
    · rcases hd with ⟨x, hx, he⟩ | ⟨x, hx, he⟩
      · exact Or.inl ⟨x.2, by simpa [← he] using hx⟩
      · exact Or.inr ⟨x.2, by simpa [← he] using hx⟩
    · intro z hz
      simpa using List.all_eq_true.mp hreq z hz
  · intro i k k' hk hk' ⟨req, hreq⟩
    have := h3 _ hk _ hk'
    simp only [Bool.or_eq_true, Bool.not_eq_true', Bool.and_eq_false_iff, beq_iff_eq] at this
    rcases this with (hne | hni) | heq
    · simp at hne
    · have : (d.imports.any (·.1 == i)) = true := List.any_eq_true.mpr ⟨(i, req), hreq, by simp⟩
      simp_all
    · exact heq
  · intro i m hm
    simpa using h4 _ hm

theorem childrenOKb_sound {c : C} {σ' : Sys String} (hx : ∀ y, (σ'.xi y).isSome = true → y ∈ σ'.execs)
    (h : childrenOKb c σ' = true) : ChildrenOK keyOf c σ' := by
  intro y hn hs
  have := List.all_eq_true.mp h y (hx y hs)
  simp only [hn, Option.isSome_none, Option.isNone_iff_eq_none, Bool.false_or, Bool.or_eq_true, decide_eq_true_eq] at this
  rcases this with hnone | hm
  · simp [hnone] at hs
  · split at hm
    · rename_i e he
      obtain ⟨d, hd, hok⟩ := defOK_some hm
      simp only [Bool.and_eq_true] at hok
      exact ⟨e, d, he, hd, linkOKb_sound hok.1, configOKb_sound hok.2⟩
    · cases hm

/-! ## The oracle state: the Core, with the keys it has seen (for dumps) -/

structure KC where
  c : C
  users : List Nat
  defKeys : List Nat
  ucapKeys : List Nat
  workerKeys : List Nat
  objKeys : List Nat

def KC.init : KC := ⟨Core.init, [], [], [], [], []⟩

def addKey (ks : List Nat) (k : Nat) : List Nat := if ks.contains k then ks else ks ++ [k]

def isAgentb (σ : Sys String) (x : ExecId) : Bool := (σ.xi x).any (·.kind == .agent)

/-- An `Act` with successor `a'`, with the environments of everything it creates (`CoreStep.step`). -/
def actA (c : C) (a' : Option AS) : Option C := do
  let a ← a'
  if childrenOKb c a.sys then some (afterAct keyOf c a) else none

/-- An `Act` whose system part is `σ'` and that leaves the contexts alone. -/
def actWith (c : C) (σ' : Option (Sys String)) : Option C := actA c (σ'.map fun s => ⟨s, c.st.ctx, c.st.rev⟩)

/-- The native's request carries its worker instance; it must be the current assignment (M2 epoch fencing). -/
def fenced (c : C) (x : ExecId) (j : Json) : Except String Bool := do
  return c.assign x == some (← gNat j "worker", ← gNat j "epoch")

/-- The agent operation carries the identity of the program that evaluated it; it must be the environment's. -/
def programOK (c : C) (x : ExecId) (j : Json) : Except String Bool := do
  let h ← gNat j "impl"
  return (c.env x).any (·.implHash == h)

/-- The execution commands, gated as `Act`. -/
def act (c : C) (j : Json) (cmd : String) : Except String (Option C) := do
  let σ := c.st.sys
  match cmd with
  | "join" => return actWith c (join σ (← gNat j "user"))
  | "req" =>
    let p ← dPrincipal (← j.getObjVal? "actor")
    let r ← dReq (← j.getObjVal? "req")
    match p with
    | .user _ => return actWith c (applyReqU σ p r)                                    -- Act.user
    | .exec x =>                                                                       -- Act.native
      return if !isAgentb σ x && (← fenced c x j) then actWith c (σ.applyReq x r) else none
  | "start" =>                                                                         -- Act.start
    let x ← dExec (← j.getObjVal? "exec")
    let cx ← dCtx (← j.getObjVal? "ctx")
    return if isAgentb σ x && (← programOK c x j) && (c.st.ctx x).isNone then
      actA c (some ⟨σ, upd c.st.ctx x (some cx), c.st.rev⟩) else none
  | "commit" =>                                                                        -- Act.commit (Commit)
    let x ← dExec (← j.getObjVal? "exec")
    let cx ← dCtx (← j.getObjVal? "ctx")
    let rs ← (← (← j.getObjVal? "reqs").getArr?).toList.mapM dReq
    let rest : Bool := match c.st.view x with
      | some v => v.ctx.s == cx.s && v.ctx.d == cx.d && rs.isEmpty
      | none => true
    return if isAgentb σ x && (← programOK c x j) && σ.computing (.exec x) && viewOK c.st x (← j.getObjVal? "view") && !rest then
      actA c ((σ.applyReqs x rs).map fun s => ⟨s, upd c.st.ctx x (some cx), upd c.st.rev x (c.st.rev x + 1)⟩) else none
  | "handle" =>                                                                        -- Act.handle (Handle)
    let x ← dExec (← j.getObjVal? "exec")
    let i ← dEvId (← j.getObjVal? "event")
    let cx ← dCtx (← j.getObjVal? "ctx")
    return if isAgentb σ x && (← programOK c x j) && σ.active (.exec x) && viewOK c.st x (← j.getObjVal? "view") then
      actA c ((admit σ (.exec x) i).map fun s => ⟨s, upd c.st.ctx x (some cx), c.st.rev⟩) else none
  | "engineHandle" =>                                                                  -- Act.engineHandle
    let x ← dExec (← j.getObjVal? "exec")
    let i ← dEvId (← j.getObjVal? "event")
    let cx ← dCtx (← j.getObjVal? "ctx")
    let rs ← (← (← j.getObjVal? "reqs").getArr?).toList.mapM dReq
    return if isAgentb σ x && (← programOK c x j) && viewOK c.st x (← j.getObjVal? "view") && rs.all allowedH then
      actA c (((admit σ (.exec x) i).bind fun s => s.applyReqsE x rs).map fun s => ⟨s, upd c.st.ctx x (some cx), c.st.rev⟩)
    else none
  | "admit" =>
    let p ← dPrincipal (← j.getObjVal? "at")
    let i ← dEvId (← j.getObjVal? "event")
    let ok ← match p with
      | .user _ => pure (σ.active p)                                                   -- Act.intake
      | .exec x => do pure (σ.active p && !isAgentb σ x && (← fenced c x j))           -- Act.nativeIntake
    return if ok then actWith c (admit σ p i) else none
  | "forwardQ" =>                                                                      -- EngineDefault.toParent
    let p ← dPrincipal (← j.getObjVal? "at")
    let i ← dEvId (← j.getObjVal? "event")
    let t ← dPrincipal (← j.getObjVal? "to")
    match p with
    | .exec x => return if isAgentb σ x && (c.env x).isSome && t == x.parent then actWith c (forwardQ σ p i t) else none
    | .user _ => return none
  | "resolveQ" =>                                                                      -- EngineDefault.fail
    let p ← dPrincipal (← j.getObjVal? "at")
    let i ← dEvId (← j.getObjVal? "event")
    let o ← dOutcome (← gStr j "outcome")
    match p with
    | .exec x =>
      return if isAgentb σ x && (c.env x).isSome && o == .failed &&
          !(σ.can (.exec x) x.parent .msg && σ.receives x.parent) then actWith c (resolveQ σ p i o) else none
    | .user _ => return none
  | "ignore" =>                                                    -- EngineStep.ignore, or EngineDefault.drop
    let p ← dPrincipal (← j.getObjVal? "at")
    let i ← dEvId (← j.getObjVal? "event")
    let msgAtAgent : Bool := match p, σ.box p with
      | .exec x, some b => isAgentb σ x && (b.inbox.find? (·.id == i)).any (·.kind == .message)
      | _, _ => false
    let ok : Bool := match p with
      | .exec x => !msgAtAgent || (c.env x).isSome
      | .user _ => true
    return if ok then actWith c (ignoreMsg σ p i) else none
  | "reflect" => return actWith c (reflect σ (← dPrincipal (← j.getObjVal? "at")) (← dEvId (← j.getObjVal? "event")))
  | "observe" => return actWith c (observe σ (← dPrincipal (← j.getObjVal? "at")) (← dEvId (← j.getObjVal? "event")))
  | "control" => return actWith c (control σ (← dExec (← j.getObjVal? "exec")) (← dEvId (← j.getObjVal? "event")))
  | "finish" =>                                                                        -- EngineStep.finish: agents
    let x ← dExec (← j.getObjVal? "exec")
    return if isAgentb σ x then actWith c (finish σ x (dBody j "value")) else none
  | "nativeEnd" =>                                                                     -- Act.nativeEnd
    let x ← dExec (← j.getObjVal? "exec")
    let o ← dOutcome (← gStr j "outcome")
    return if (← fenced c x j) && (c.st.ctx x).isNone then actWith c (nativeEnd σ x o (dBody j "value")) else none
  | s => throw s!"unknown command {s}"

/-! ## Metadata and creation (`CoreStep`) -/

def dKind (s : String) : Except String XKind :=
  match s with
  | "agent" => .ok .agent
  | "native" => .ok .native
  | s => .error s!"kind {s}"

def gNats (j : Json) (k : String) : Except String (List Nat) := do
  match natList (← j.getObjVal? k) with
  | some l => return l
  | none => throw s!"{k}: list of naturals expected"

def gPairs (j : Json) (k : String) : Except String (List (Nat × Nat)) := do
  match pairList (← j.getObjVal? k) with
  | some l => return l
  | none => throw s!"{k}: list of pairs expected"

def dDef (j : Json) : Except String Def := do
  return ⟨← gNat j "defHash", ← gNat j "implHash", ← dKind (← gStr j "kind"), ← gNats j "requires", ← gPairs j "imports",
    ← gPairs j "slots", ← gNats j "schema", ← gPairs j "defaults", ← gPairs j "links", ← gPairs j "data"⟩

def under (b x : ExecId) : Bool := x.user == b.user && b.path.isPrefixOf x.path

instance (b : ExecId) : DecidablePred (Under b) := fun x =>
  decidable_of_iff (under b x = true) (by simp [under, Under, List.isPrefixOf_iff_prefix])

def liveb (σ : Sys String) (x : ExecId) : Bool := liveIn σ x

/-- `CoreStep.create`, decided. -/
def create (c : C) (n k : Nat) (a : Option String) (caps : List Nat) (cfg binds : List (Nat × Nat)) (scope : List Nat) :
    Option C := do
  let d ← c.defs k
  if c.published k && ((a.bind keyOf).map (·.1)) == some k && subb caps (c.ucaps n) && subb d.requires caps &&
      configOKb d (cfg ++ d.defaults) && linkOKb c d binds scope caps && c.st.sys.active (.user n) then
    some (afterCreate c n k d a caps cfg binds scope)
  else none

def metaStep (kc : KC) (j : Json) (cmd : String) : Except String (Option KC) := do
  let c := kc.c
  let σ := c.st.sys
  match cmd with
  | "register" =>
    let k ← gNat j "key"
    let d ← dDef (← j.getObjVal? "def")
    return if c.hist k == none || c.hist k == some (d.defHash, d.implHash) then
      some { kc with c := afterRegister c k d, defKeys := addKey kc.defKeys k } else none
  | "deprecate" =>
    let k ← gNat j "key"
    return some { kc with c := { c with published := upd c.published k false } }
  | "retire" =>
    let k ← gNat j "key"
    let inUse := σ.execs.any fun x => match c.env x with
      | some e => e.key == k || e.bindings.any (·.2 == k)
      | none => false
    return if inUse then none else some { kc with c := { c with defs := upd c.defs k none, published := upd c.published k false } }
  | "grantUser" =>
    let n ← gNat j "user"
    let cs ← gNats j "caps"
    return some { kc with c := { c with ucaps := upd c.ucaps n cs }, ucapKeys := addKey kc.ucapKeys n }
  | "restrict" =>
    let b ← dExec (← j.getObjVal? "exec")
    let cs ← gNats j "caps"
    return some { kc with c := { c with env := restrictEnv c b cs } }
  | "registerWorker" =>
    let w ← gNat j "worker"
    let offers ← gNats j "offers"
    return if (c.workers w).isNone then
      some { kc with c := { c with workers := upd c.workers w (some ⟨offers⟩) }, workerKeys := addKey kc.workerKeys w } else none
  | "assign" =>
    let x ← dExec (← j.getObjVal? "exec")
    let w ← gNat j "worker"
    return match c.env x, c.workers w, σ.xi x with
      | some e, some wk, some i =>
        if wk.offers.contains e.implHash && i.kind == .native && !i.life.isEnded then
          some { kc with c := afterAssign c x w } else none
      | _, _, _ => none
  | "recover" =>
    let x ← dExec (← j.getObjVal? "exec")
    return some { kc with c := { c with assign := upd c.assign x none, grants := c.grants.filter (fun g => decide (g.exec ≠ x)) } }
  | "grantData" =>
    let x ← dExec (← j.getObjVal? "exec")
    let w ← gNat j "worker"
    let ep ← gNat j "epoch"
    let pre ← gNat j "pre"
    let mode ← gNat j "mode"
    return match c.env x with
      | some e =>
        if c.assign x == some (w, ep) && e.data.contains (pre, mode) && liveb σ x then
          some { kc with c := { c with grants := ⟨x, w, ep, pre, mode⟩ :: c.grants } } else none
      | none => none
  | "publishObject" =>
    let o ← gNat j "object"
    let h ← gNat j "hash"
    return if (c.objects o).isNone then
      some { kc with c := { c with objects := upd c.objects o (some h) }, objKeys := addKey kc.objKeys o } else none
  | "reference" =>
    let o ← gNat j "object"
    let h ← gNat j "holder"
    return if (c.objects o).isSome then some { kc with c := { c with holders := (o, h) :: c.holders } } else none
  | "release" =>
    let o ← gNat j "object"
    let h ← gNat j "holder"
    return if c.holders.contains (o, h) then some { kc with c := { c with holders := c.holders.erase (o, h) } } else none
  | "gc" =>
    let o ← gNat j "object"
    return if c.holders.all (·.1 != o) then some { kc with c := { c with objects := upd c.objects o none } } else none
  | "create" =>
    let n ← gNat j "user"
    let k ← gNat j "key"
    let r := create c n k (dBody j "intent") (← gNats j "caps") (← gPairs j "config") (← gPairs j "binds") (← gNats j "scope")
    return r.map fun c' => { kc with c := c' }
  | _ => do
    let r ← act c j cmd
    let us ← if cmd == "join" then (do let n ← gNat j "user"; pure (kc.users ++ [n])) else pure kc.users
    return r.map fun c' => { kc with c := c', users := us }

/-! ## Dump -/

def jNats (l : List Nat) : Json := Json.arr (l.map (fun (n : Nat) => (n : Json))).toArray
def jPairs (l : List (Nat × Nat)) : Json := Json.arr (l.map (fun p => Json.arr #[(p.1 : Json), (p.2 : Json)])).toArray
def jDef (d : Def) : Json :=
  Json.mkObj [("defHash", d.defHash), ("implHash", d.implHash), ("kind", if d.kind == .agent then "agent" else "native"),
    ("requires", jNats d.requires), ("imports", jPairs d.imports), ("slots", jPairs d.slots), ("schema", jNats d.schema),
    ("defaults", jPairs d.defaults), ("links", jPairs d.links), ("data", jPairs d.data)]

def jEnv (e : Env) : Json :=
  Json.mkObj [("key", e.key), ("implHash", e.implHash), ("caps", jNats e.caps), ("bindings", jPairs e.bindings),
    ("config", jPairs e.config), ("scope", jNats e.scope), ("data", jPairs e.data)]

def coreDump (kc : KC) : Json :=
  let c := kc.c
  let σ := c.st.sys
  Json.mkObj [
    ("kernel", dump σ kc.users),
    ("defs", Json.arr (kc.defKeys.map fun (k : Nat) => Json.mkObj [("key", k), ("def", jOpt jDef (c.defs k)),
      ("hist", jOpt (fun h => jPairs [h]) (c.hist k)), ("published", c.published k)]).toArray),
    ("env", Json.arr (σ.execs.map fun x => Json.mkObj [("exec", jExecId x), ("env", jOpt jEnv (c.env x)),
      ("assign", jOpt (fun a => jPairs [a]) (c.assign x))]).toArray),
    ("ucaps", Json.arr (kc.ucapKeys.map fun (n : Nat) => Json.mkObj [("user", n), ("caps", jNats (c.ucaps n))]).toArray),
    ("workers", Json.arr (kc.workerKeys.map fun (w : Nat) => Json.mkObj [("worker", w),
      ("offers", jOpt (fun wk => jNats wk.offers) (c.workers w))]).toArray),
    ("agents", Json.arr (σ.execs.map fun x => Json.mkObj [("exec", jExecId x), ("ctx", jOpt jCtx (c.st.ctx x)),
      ("rev", c.st.rev x)]).toArray),
    ("epoch", c.epoch),
    ("grants", Json.arr (c.grants.map fun g => Json.mkObj [("exec", jExecId g.exec), ("worker", g.worker),
      ("epoch", g.epoch), ("pre", g.pre), ("mode", g.mode)]).toArray),
    ("objects", Json.arr (kc.objKeys.map fun (o : Nat) => Json.mkObj [("object", o), ("hash", jOpt (fun (h : Nat) => (h : Json)) (c.objects o))]).toArray),
    ("holders", jPairs c.holders)]

def coreStep (kc : KC) (j : Json) : Except String (KC × Json) := do
  let cmd ← gStr j "cmd"
  if cmd == "dump" then return (kc, Json.mkObj [("ok", true), ("state", coreDump kc)])
  match ← metaStep kc j cmd with
  | some kc' => return (kc', Json.mkObj [("ok", true)])
  | none => return (kc, Json.mkObj [("ok", false), ("refused", cmd)])

end Entelia.CoreOracle
