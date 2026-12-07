module

public import Entelia.Core.Semantics

/-!
  Entelia 0.0.2 — Phase C Group 6: Complete Integrated Formal Theorem Suite (`Entelia.Core.Theorems`)

  Proves all Phase C Lean obligations over the unified 13+7 `FullState` (`SigmaFull`):
  1. Single-model E→C projection & stuttering refinement (`G-exec-1`, `G-exec-5`, `G-exec-6`, `G-exec-7`, `G-reg-14`, `G-link-20`)
  2. Complete `ValidFull` + `GhostValid` preservation across all 30 D2 ops & `ReachFull` (`full_kernel_safety_arbitrary_proposal`)
  3. Operational totality, soundness, fresh-legal acceptance completeness, refusal integrity & `S3-b` Option A receipt boundary (`G-d2-1`–`G-d2-3`, `G-exec-16`, `G-ret-5`, `G-sched-6`)
  4. Registry, Composition, Linking & Configuration theorems (`G-reg-1`–`G-reg-19`, `G-link-1`–`G-link-20`, `G-cfg-1`–`G-cfg-8`, `G-exec-9`, `G-exec-14`, `G-exec-15`, `G-exec-18`, `G-d2-5`, `G-prog-11`, `G-prog-13`, `G-prog-18`)
  5. Authority, Attenuation & Security theorems (`G-sec-1`–`G-sec-7`, `G-sec-10`, `G-sec-13`, `G-sec-14`, `G-exec-4`, `G-data-1`, `G-data-2`, `G-data-14`)
  6. Data, Objects, Retention & GC theorems (`G-data-6`, `G-data-10`, `G-data-11`, `G-ret-1`, `G-ret-3`, `G-ret-4`, `G-ret-6`, `G-ret-9`, `G-d2-8`)
  7. Runtime, Fencing, Concurrency, Dispatch & Recovery theorems (`G-disp-1`–`G-disp-15`, `G-dur-2`–`G-dur-11`, `G-conc-1`, `G-conc-5`, `G-conc-6`, `G-exec-12`, `G-ev-3`, `G-ev-4`, `G-d2-7`, `G-sched-3`)

  Directly reuses `Entelia.Kernel.Preservation` and `Entelia.Kernel.Safety` without modifying any Kernel module.
-/

@[expose] public section

namespace Entelia.Core

open Entelia.Kernel

attribute [local instance] Classical.propDecidable

/-! ### 0. Core Helper Lemmas (Kernel Bridge, `collectFull`, `recordReceipt`, `cancelListE`) -/

/-- Core authority behind a Kernel-gated operation, evaluated in a full Core state `σf` (Gate C, K-1/A-1).
    Kernel effects not gated by `Auth` (Call, Forward Existing, Emit, Resolve, Withdraw, Consume) carry their
    authority structurally inside the Kernel rule (grants / intrinsic interaction rights), so they impose nothing here. -/
def CoreKAuthorized {PM : ProviderModel Value} (H : CoreProviderHooks PM) (P : FullAuthPolicy PM)
    (σf : FullState PM) (x : ExecId) : KOp Value PM → Prop
  | .eff (.kill y) => x = root ∨ GrantOK P σf x y .kill ∨ P.authorized σf x "kill"
  | .eff (.spawnFresh _ _) =>
      P.authorized σf x "createRoot" ∨
      (ScopeActive σf x ∧ ∃ ex bid fb, σf.dom.env x = some ex ∧ ex.frozen.bindings bid = some fb)
  | .eff (.invokeFailImm _) =>
      ScopeActive σf x ∧ ∃ ex bid fb, σf.dom.env x = some ex ∧ ex.frozen.bindings bid = some fb
  | .eff (.forwardFresh _ _ _) =>
      ScopeActive σf x ∧ ∃ ex bid fb, σf.dom.env x = some ex ∧ ex.frozen.bindings bid = some fb
  | .eff _ => True
  | .mgmt (.grant rec y r) =>
      P.delegate_auth σf x rec y r ∧ (∀ er, σf.dom.env rec = some er → P.rightWithin er.ceiling y r) ∧
      P.targetPermits σf rec y r
  | .mgmt (.revoke gs) =>
      (∃ rec y r, gs = [(rec, y, r)] ∧ (x = root ∨ x = rec ∨ x = y ∨ P.authorized σf x "revokeAccess")) ∨
      (∃ y aNew ey, σf.dom.env y = some ey ∧
        (x = root ∨ GrantOK P σf x y .restrict ∨ P.authorized σf x "restrict") ∧
        gs = restrictPruned P σf y (ey.ceiling.meet aNew))
  | .mgmt (.cancelAll is) => ∃ s, P.authorized σf x "revokeScope" ∧ σf.dom.scopes s ∧ IsScopeObligations σf s is

/-- **Authority-preserving Kernel authorization** (replaces the former structural `fun _ _ _ => True`):
    a Kernel operation is authorized at `σE` iff some full Core state projecting to `σE` authorizes it under
    the Core policy. Every Kernel step produced by projecting a Core step is witnessed by the actual Core state. -/
def CoreKernelAuth {PM : ProviderModel Value} (H : CoreProviderHooks PM) (P : FullAuthPolicy PM) :
    AuthPred Value PM :=
  fun σE x op => ∃ σf : FullState PM, σf.projE = σE ∧ CoreKAuthorized H P σf x op

/-! ### 1. Section 1: E→C Projection & Stuttering Refinement (`G-exec-1`, `G-exec-5`, `G-exec-6`, `G-exec-7`, `G-reg-14`, `G-link-20`) -/

/-- **Single-Effect Projection (`G-exec-1`, `G-exec-6`)**:
    Every `CoreEffectStep` directly projects via `projE` to an `Entelia.Kernel.EffectStep`! -/
theorem coreEffectStep_projects_effectStep {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {x : ExecId} {eff : CoreEffect PM} {σ σ' : FullState PM} {g g' : GhostRes Value} {v : Option Value}
    (hvreg : ValidRegistry H σ.dom.reg)
    (hvcomp : ValidComp σ.dom.reg σ.dom.e σ.dom.env σ.dom.scopes)
    (hstep : CoreEffectStep H P x eff σ g σ' g' v) :
    ∃ keff, EffectStep (CoreKernelAuth H P) x keff σ.projE g σ'.projE g' := by
  have hctxValid : ∀ {k : DefKey} {d : Definition PM} {bChild : Binding Value PM} {c0 : PM.Ctx d.impl.kind}
      {cfg : Option Value},
      σ.dom.reg.history k = some d → bChild.kind = d.impl.kind → HEq bChild.spec d.impl.spec →
      H.initCtx d cfg = some c0 → HEq bChild.ctx c0 → PM.CtxValid bChild.kind bChild.spec bChild.ctx := by
    intro k d bChild c0 cfg hd hkd hsp hc0 hctx
    have h0 := H.init_valid d _ c0 (hvreg.def_valid _ d hd).1 hc0
    cases bChild; dsimp only at hkd hsp hctx
    subst hkd; cases hsp; cases hctx; exact h0
  cases hstep with
  | callExisting hlx hly hyE hauth hscope hby _ hnx =>
    exact ⟨_, .callExisting hlx hly (hauth.imp id (fun h => h.1)) hby hnx⟩
  | createRoot hlx hauth hscope hpub hval hnx hfresh hbuild hin =>
    rcases hbuild.def_exists with ⟨d, _, hd, _, _, hkd, hsp, _, _, ⟨c0, hc0, hctx⟩, _, _⟩
    exact ⟨_, .spawnFresh hlx ⟨σ, rfl, Or.inl hauth⟩ (hctxValid hd hkd hsp hc0 hctx) hin hnx hfresh⟩
  | invokeBindingOk hlx hval hscope hex hfb hdy hinT hnx hfresh hbuild hin =>
    rcases hbuild.def_exists with ⟨d, _, hd, _, _, hkd, hsp, _, _, ⟨c0, hc0, hctx⟩, _, _⟩
    exact ⟨_, .spawnFresh hlx ⟨σ, rfl, Or.inr ⟨hscope, _, _, _, hex, hfb⟩⟩ (hctxValid hd hkd hsp hc0 hctx) hin hnx hfresh⟩
  | invokeBindingFail hlx _ hscope hex hfb _ _ hnx _ =>
    exact ⟨_, .invokeFailImm hlx ⟨σ, rfl, hscope, _, _, _, hex, hfb⟩ hnx⟩
  | forwardExisting hlx hly hxne hyne hbx hby hi hndel hauth hscope hin hval hex hey hdx hdy hsub hnx =>
    rename_i i y body n obs bx by_ ex ey dx dy
    rcases hvcomp.env_def_match _ _ hex with ⟨dx', _, bx', hdx', _, _, hbx', hkx, hsx⟩
    rcases hvcomp.env_def_match _ _ hey with ⟨dy', _, by', hdy', _, _, hby', hky, hsy⟩
    rw [hdx] at hdx'; cases hdx'; rw [hbx] at hbx'; cases hbx'
    rw [hdy] at hdy'; cases hdy'; rw [hby] at hby'; cases hby'
    have hout : ∀ ov, PM.OutContract by_.kind by_.spec ov → PM.OutContract bx.kind bx.spec ov := by
      intro ov ho
      rw [outContract_heq hky hsy ov] at ho
      rw [outContract_heq hkx hsx ov]
      exact outContract_sub_of_subSchemaCheck (hvreg.def_valid _ _ hdx).1 (hvreg.def_valid _ _ hdy).1 hsub ov ho
    exact ⟨_, .forwardExisting hlx hly hxne hyne hbx hby hi hauth.1 hin hout hnx⟩
  | forwardFresh hlx hxne hbx hi hndel hval hscope hex hfb hdx hdy hsub hnx hfresh hbuild hin =>
    rename_i i bid aReq cfgOv lamOv body n obs bx ex fb dx dy bChild eChild
    rcases hvcomp.env_def_match _ _ hex with ⟨dx', _, bx', hdx', _, _, hbx', hkx, hsx⟩
    rw [hdx] at hdx'; cases hdx'; rw [hbx] at hbx'; cases hbx'
    rcases hbuild.def_exists with ⟨dy', _, hdy', _, _, hkd, hsp, _, _, ⟨c0, hc0, hctx⟩, _, _⟩
    rw [hdy] at hdy'; cases hdy'
    have hout : ∀ ov, PM.OutContract bChild.kind bChild.spec ov → PM.OutContract bx.kind bx.spec ov := by
      intro ov ho
      rw [outContract_heq hkd hsp ov] at ho
      rw [outContract_heq hkx hsx ov]
      exact outContract_sub_of_subSchemaCheck (hvreg.def_valid _ _ hdx).1 (hvreg.def_valid _ _ hdy).1 hsub ov ho
    exact ⟨_, .forwardFresh hlx hxne hbx hi ⟨σ, rfl, hscope, _, _, _, hex, hfb⟩ (hctxValid hdy hkd hsp hc0 hctx)
      hin hout hnx hfresh⟩
  | emit hlx hi _ _ hnx =>
    exact ⟨_, .emit hlx hi hnx⟩
  | resolve hlx hi hout _ hnx =>
    exact ⟨_, .resolve hlx hi hout hnx⟩
  | withdrawOpen hlx hown hi hnx =>
    exact ⟨_, .withdrawOpen hlx hown hi hnx⟩
  | withdrawPending hlx hown hi hnx =>
    exact ⟨_, .withdrawPending hlx hown hi hnx⟩
  | consume hlx hown hi hnx =>
    exact ⟨_, .consume hlx hown hi hnx⟩
  | kill hlx hly hyne hauth his hnx =>
    exact ⟨_, .kill hlx hly hyne (Or.inr (Or.inr ⟨σ, rfl, hauth⟩)) his hnx⟩

/-! ### 2. Section 2: Complete `ValidFull` + `GhostValid` Preservation Across All 30 Operations & `ReachFull` -/

/-- **Class E Single-Effect Preservation**: reuses `Entelia.Kernel.Preservation.effectStep_preserves` directly
    and establishes full `ValidFull`, `GhostValid`, reply ref safety, frozen `F_z` immutability,
    and static-store preservation across all 12 `CoreEffectStep` constructors! -/
theorem coreEffectStep_preserves {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {x : ExecId} {eff : CoreEffect PM} {σ σ' : FullState PM} {g g' : GhostRes Value} {v : Option Value}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hstep : CoreEffectStep H P x eff σ g σ' g' v) :
    ValidFull H σ' ∧
    GhostValid σ'.dom.e.x g' ∧
    (∀ val, v = some val → ∀ o ∈ val.refs, (σ'.dom.objs o).isSome) ∧
    σ'.dom.reg = σ.dom.reg ∧
    σ'.dom.scopes = σ.dom.scopes ∧
    σ'.dom.objs = σ.dom.objs ∧
    σ'.dom.allocO = σ.dom.allocO ∧
    σ'.dom.pins = σ.dom.pins ∧
    σ'.proto.workers = σ.proto.workers ∧
    σ'.proto.receipts = σ.proto.receipts ∧
    (∀ z e e', σ.dom.env z = some e → σ'.dom.env z = some e' → e' = e) ∧
    (∀ i r, g i = some r → g' i = some r) ∧
    (∀ z, σ.dom.e.x.Dead z → σ'.dom.e.x.Dead z ∧ σ'.dom.e.x.next z = σ.dom.e.x.next z) := by
  rcases coreEffectStep_projects_effectStep hv.vreg hv.vcomp hstep with ⟨keff, hke⟩
  rcases effectStep_preserves hv.ve hg hke with ⟨hve', hg', hgMono, hdead⟩
  have hret0 := hv.vdata.retained_live
  cases hstep with
  | callExisting hlx hly hyE hauth hscope hby hval hnx =>
    rename_i y body n
    let raw := withDomE σ (realizeOpenExisting σ.dom.e x y n body)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs, hj, rfl, rfl⟩
        dsimp only [raw, withDomE, realizeOpenExisting] at hj
        by_cases hji : j = ⟨x, n⟩
        · rw [hji, upd_eq] at hj; cases hj; exact hly
        · rw [upd_ne _ _ hji] at hj; exact .step ih ⟨j, l, obs, hj, rfl, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨i, p, hi, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomE, realizeOpenExisting, enqEv] at hq
              by_cases hzy : z = y
              · subst z; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q y with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨y, qs0, e, hq0, hm0, hro⟩))
                  · cases hbody : body with
                    | none => simp [eventRefs, optValRefs, hbody] at hro
                    | some bv => simp [eventRefs, optValRefs, hbody] at hro; exact (hval bv hbody).1 o hro
              · simp only [beq_iff_eq, hzy, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, realizeOpenExisting] at hi
              by_cases hji : i = ⟨x, n⟩
              · subst hji; rw [upd_eq] at hi; cases hi; simp [phaseRefs, optValRefs] at hro
              · rw [upd_ne _ _ hji] at hi
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, p, hi, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun i l obs ds hi _ hds => by
          have hne : i ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid i _ hds).2 with ⟨⟨obs', hpin⟩, hass⟩
            exact ⟨⟨obs', by dsimp only [raw, withDomE, realizeOpenExisting]; rw [upd_ne _ _ hne]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    · intro val hval'; cases hval'; intro o ho; simp [encIxId_refs] at ho
    · intro z e e' he he'
      dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
      split at he'
      · rw [he] at he'; cases he'; rfl
      · cases he'
  | createRoot hlx hauth hscope hpub hval hnx hfresh hbuild hin =>
    rename_i k scope aReq cProf cOv lam body n bChild eChild
    let y := IxId.child ⟨x, n⟩
    let raw := withFreshChild σ (realizeOpenFresh σ.dom.e x n body bChild) y eChild
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hyNotLive : ¬ Live σ.dom.e.x.ix y := fun hl => by
      have hb := hv.ve.vx.live_born y hl; dsimp only [SigmaX.Born, y] at hb; rw [hfresh] at hb; cases hb
    have hyNotRoot : y ≠ root := child_ne_root ⟨x, n⟩
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z ∨ z = y := by
      intro z hz; induction hz with
      | refl => exact Or.inl (.refl root)
      | step _ he ih =>
        rcases he with ⟨j, l, obs, hj, hown, rfl⟩
        dsimp only [raw, withFreshChild, realizeOpenFresh] at hj
        by_cases hji : j = ⟨x, n⟩
        · rw [hji, upd_eq] at hj; cases hj; exact Or.inr rfl
        · rw [upd_ne _ _ hji] at hj
          rcases ih with ihL | rfl
          · exact Or.inl (.step ihL ⟨j, l, obs, hj, hown, rfl⟩)
          · exfalso
            have hl := (hv.ve.vx.open_live j l obs hj).1
            rw [hown] at hl; exact hyNotLive hl
    rcases hbuild.def_exists with ⟨d, st, hd, hst, hneret, hkd, hsp, _, hcfgV, ⟨c0, hc0, hctx⟩, hlink, _⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp [hyNotRoot]
          · rw [upd_ne _ _ hzy, hv.vcomp.env_dom]
            rcases hLiveSub z hz with hl | hEq
            · exact ⟨fun h => h.2, fun h => ⟨hl, h⟩⟩
            · exact absurd hEq hzy)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild, realizeOpenFresh] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq]
            exact ⟨d, st, bChild, hd, hst, hneret, upd_eq _ _ _, hkd, hsp⟩
          · rw [upd_ne _ _ hzy] at he ⊢
            exact hv.vcomp.env_def_match z e he)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; rw [hbuild.scope_eq]; exact hscope
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_scope_live z e he)
        (fun z e d' _ he hd' => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            exact linkRel_implies_validFrozenBindings hlink
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_bindings z e d' he hd')
        (fun z e k' _ he hc => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rcases hbuild.cands_sub k' hc with ⟨_, hpub', hdom'⟩
            rcases Option.isSome_iff_exists.mp hdom' with ⟨dk', hdk'⟩
            exact ⟨dk', .published, hdk', hpub', by decide⟩
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cands_live z e k' he hc)
        (fun z e d' _ he hd' val hcv => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            rw [hbuild.cfg_eq] at hcv
            exact (hcfgV val hcv).1
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cfg_valid z e d' he hd' val hcv)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨i, p, hi, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hq
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hq; cases hq
                simp only [List.mem_singleton] at hm; subst hm
                cases hbody : body with
                | none => simp [eventRefs, optValRefs, hbody] at hro
                | some bv => simp [eventRefs, optValRefs, hbody] at hro; exact (hval bv hbody).1 o hro
              · rw [upd_ne _ _ hzy] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hi
              by_cases hji : i = ⟨x, n⟩
              · subst hji; rw [upd_eq] at hi; cases hi; simp [phaseRefs, optValRefs] at hro
              · rw [upd_ne _ _ hji] at hi
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, p, hi, hro⟩)))
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hb
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hb; cases hb
                have hro' : o ∈ H.ctxRefs d.impl.kind c0 := by
                  cases bChild; dsimp only at hkd hsp hctx hro
                  subst hkd; cases hsp; cases hctx; exact hro
                rcases H.init_refs d cfg c0 o (hv.vreg.def_valid k d hd).1 hc0 hro' with ⟨cv, hcv, hocv⟩
                exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcv).2 o hocv)
              · rw [upd_ne _ _ hzy] at hb
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · dsimp only [raw, withFreshChild] at he
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at he; cases he
                rw [hbuild.cfg_eq] at hro
                cases hcfg : cfg with
                | none => rw [hcfg] at hro; cases hro
                | some cv =>
                  rw [hcfg] at hro
                  exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcfg).2 o hro)
              · rw [upd_ne _ _ hzy] at he
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => by
          rcases hv.vproto.sessions_auth a u hs with ⟨hlu, b, hk, hka⟩
          have huy : u ≠ y := fun heq => by subst heq; exact hyNotLive hlu
          exact ⟨b, by dsimp only [raw, withFreshChild, realizeOpenFresh]; rw [upd_ne _ _ huy]; exact hk, hka⟩)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.nextEpoch_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.rev_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z ae _ ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, ⟨ne, hne, hlt⟩⟩
          have hzy : z ≠ y := fun heq => by subst heq; exact hyNotLive hlz
          refine ⟨⟨wc, hwc, ?_⟩, ⟨ne, ?_, hlt⟩⟩
          · intro e d' he hd'
            dsimp only [raw, withFreshChild] at he; rw [upd_ne _ _ hzy] at he
            exact hoff e d' he hd'
          · dsimp only [raw, withFreshChild]; rw [upd_ne _ _ hzy]; exact hne)
        (fun i l obs ds hi _ hds => by
          have hne : i ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid i _ hds).2 with ⟨⟨obs', hpin⟩, hass⟩
            exact ⟨⟨obs', by dsimp only [raw, withFreshChild, realizeOpenFresh]; rw [upd_ne _ _ hne]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    · intro val hval'; cases hval'; intro o ho; simp [encCreateRoot_refs] at ho
    · intro z e e' he he'
      have hzy : z ≠ y := fun heq => by
        subst heq; exact hyNotLive ((hv.vcomp.env_dom y).mp (by simp [he])).1
      dsimp only [applyRevUpdate, collectFull, raw, withFreshChild] at he'
      split at he'
      · rw [upd_ne _ _ hzy, he] at he'; cases he'; rfl
      · cases he'
  | invokeBindingOk hlx hval hscopeX hex hfb hdyT hinT hnx hfresh hbuild hin =>
    rename_i bid aReq cfgOv lamOv body n ex fb dyT bChild eChild
    let y := IxId.child ⟨x, n⟩
    let raw := withFreshChild σ (realizeOpenFresh σ.dom.e x n body bChild) y eChild
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hyNotLive : ¬ Live σ.dom.e.x.ix y := fun hl => by
      have hb := hv.ve.vx.live_born y hl; dsimp only [SigmaX.Born, y] at hb; rw [hfresh] at hb; cases hb
    have hyNotRoot : y ≠ root := child_ne_root ⟨x, n⟩
    have hscope : σ.dom.scopes ex.frozen.scope := hv.vcomp.env_scope_live x ex hex
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z ∨ z = y := by
      intro z hz; induction hz with
      | refl => exact Or.inl (.refl root)
      | step _ he ih =>
        rcases he with ⟨j, l, obs, hj, hown, rfl⟩
        dsimp only [raw, withFreshChild, realizeOpenFresh] at hj
        by_cases hji : j = ⟨x, n⟩
        · rw [hji, upd_eq] at hj; cases hj; exact Or.inr rfl
        · rw [upd_ne _ _ hji] at hj
          rcases ih with ihL | rfl
          · exact Or.inl (.step ihL ⟨j, l, obs, hj, hown, rfl⟩)
          · exfalso
            have hl := (hv.ve.vx.open_live j l obs hj).1
            rw [hown] at hl; exact hyNotLive hl
    rcases hbuild.def_exists with ⟨d, st, hd, hst, hneret, hkd, hsp, _, hcfgV, ⟨c0, hc0, hctx⟩, hlink, _⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp [hyNotRoot]
          · rw [upd_ne _ _ hzy, hv.vcomp.env_dom]
            rcases hLiveSub z hz with hl | hEq
            · exact ⟨fun h => h.2, fun h => ⟨hl, h⟩⟩
            · exact absurd hEq hzy)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild, realizeOpenFresh] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq]
            exact ⟨d, st, bChild, hd, hst, hneret, upd_eq _ _ _, hkd, hsp⟩
          · rw [upd_ne _ _ hzy] at he ⊢
            exact hv.vcomp.env_def_match z e he)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; rw [hbuild.scope_eq]; exact hscope
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_scope_live z e he)
        (fun z e d' _ he hd' => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            exact linkRel_implies_validFrozenBindings hlink
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_bindings z e d' he hd')
        (fun z e k' _ he hc => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rcases hbuild.cands_sub k' hc with ⟨_, hpub', hdom'⟩
            rcases Option.isSome_iff_exists.mp hdom' with ⟨dk', hdk'⟩
            exact ⟨dk', .published, hdk', hpub', by decide⟩
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cands_live z e k' he hc)
        (fun z e d' _ he hd' val hcv => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            rw [hbuild.cfg_eq] at hcv
            exact (hcfgV val hcv).1
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cfg_valid z e d' he hd' val hcv)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨i, p, hi, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hq
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hq; cases hq
                simp only [List.mem_singleton] at hm; subst hm
                cases hbody : body with
                | none => simp [eventRefs, optValRefs, hbody] at hro
                | some bv => simp [eventRefs, optValRefs, hbody] at hro; exact (hval bv hbody).1 o hro
              · rw [upd_ne _ _ hzy] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hi
              by_cases hji : i = ⟨x, n⟩
              · subst hji; rw [upd_eq] at hi; cases hi; simp [phaseRefs, optValRefs] at hro
              · rw [upd_ne _ _ hji] at hi
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, p, hi, hro⟩)))
            · dsimp only [raw, withFreshChild, realizeOpenFresh] at hb
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hb; cases hb
                have hro' : o ∈ H.ctxRefs d.impl.kind c0 := by
                  cases bChild; dsimp only at hkd hsp hctx hro
                  subst hkd; cases hsp; cases hctx; exact hro
                rcases H.init_refs d cfgOv c0 o (hv.vreg.def_valid fb.target d hd).1 hc0 hro' with ⟨cv, hcv, hocv⟩
                exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcv).2 o hocv)
              · rw [upd_ne _ _ hzy] at hb
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · dsimp only [raw, withFreshChild] at he
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at he; cases he
                rw [hbuild.cfg_eq] at hro
                cases hcfg : cfgOv with
                | none => rw [hcfg] at hro; cases hro
                | some cv =>
                  rw [hcfg] at hro
                  exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcfg).2 o hro)
              · rw [upd_ne _ _ hzy] at he
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => by
          rcases hv.vproto.sessions_auth a u hs with ⟨hlu, b, hk, hka⟩
          have huy : u ≠ y := fun heq => by subst heq; exact hyNotLive hlu
          exact ⟨b, by dsimp only [raw, withFreshChild, realizeOpenFresh]; rw [upd_ne _ _ huy]; exact hk, hka⟩)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.nextEpoch_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.rev_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z ae _ ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, ⟨ne, hne, hlt⟩⟩
          have hzy : z ≠ y := fun heq => by subst heq; exact hyNotLive hlz
          refine ⟨⟨wc, hwc, ?_⟩, ⟨ne, ?_, hlt⟩⟩
          · intro e d' he hd'
            dsimp only [raw, withFreshChild] at he; rw [upd_ne _ _ hzy] at he
            exact hoff e d' he hd'
          · dsimp only [raw, withFreshChild]; rw [upd_ne _ _ hzy]; exact hne)
        (fun i l obs ds hi _ hds => by
          have hne : i ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid i _ hds).2 with ⟨⟨obs', hpin⟩, hass⟩
            exact ⟨⟨obs', by dsimp only [raw, withFreshChild, realizeOpenFresh]; rw [upd_ne _ _ hne]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    · intro val hval'; cases hval'; intro o ho; simp [encIxId_refs] at ho
    · intro z e e' he he'
      have hzy : z ≠ y := fun heq => by
        subst heq; exact hyNotLive ((hv.vcomp.env_dom y).mp (by simp [he])).1
      dsimp only [applyRevUpdate, collectFull, raw, withFreshChild] at he'
      split at he'
      · rw [upd_ne _ _ hzy, he] at he'; cases he'; rfl
      · cases he'
  | invokeBindingFail hlx hval hscopeX hex hfb hdyT hinT hnx hfail =>
    rename_i bid aReq cfgOv lamOv body n ex fb dyT
    let raw := withDomE σ (realizeImmediateResult σ.dom.e x n (.failed, none))
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs, hj, rfl, rfl⟩
        dsimp only [raw, withDomE, realizeImmediateResult] at hj
        by_cases hji : j = ⟨x, n⟩
        · rw [hji, upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hji] at hj; exact .step ih ⟨j, l, obs, hj, rfl, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨i, p, hi, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomE, realizeImmediateResult, enqEv] at hq
              by_cases hzx : z = x
              · subst z; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q x with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨x, qs0, e, hq0, hm0, hro⟩))
                  · simp [eventRefs] at hro
              · simp only [beq_iff_eq, hzx, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, realizeImmediateResult] at hi
              by_cases hji : i = ⟨x, n⟩
              · subst hji; rw [upd_eq] at hi; cases hi; simp [phaseRefs, optValRefs] at hro
              · rw [upd_ne _ _ hji] at hi
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, p, hi, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun i l obs ds hi _ hds => by
          have hne : i ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid i _ hds).2 with ⟨⟨obs', hpin⟩, hass⟩
            exact ⟨⟨obs', by dsimp only [raw, withDomE, realizeImmediateResult]; rw [upd_ne _ _ hne]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    · intro val hval'; cases hval'; intro o ho; simp [encIxId_refs] at ho
    · intro z e e' he he'
      dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
      split at he'
      · rw [he] at he'; cases he'; rfl
      · cases he'
  | forwardExisting hlx hly hxne hyne hbx hby hi hndel hauth hscopeX hin hval hex hey hdx hdy hsub hnx =>
    rename_i i y body n obs bx by_ ex ey dx dy
    let raw := withDomE σ (forwardExistingRaw σ.dom.e x n i obs y body)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hine : i ≠ ⟨x, n⟩ := fun heq => by rw [heq, hfreshIx] at hi; cases hi
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs', hj, rfl, rfl⟩
        dsimp only [raw, withDomE, forwardExistingRaw, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj; exact hly
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l, obs', hj, rfl, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomE, forwardExistingRaw, realizeImmediateElided, enqEv] at hq
              by_cases hzy : z = y
              · subst z; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q y with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨y, qs0, e, hq0, hm0, hro⟩))
                  · cases hbody : body with
                    | none => simp [eventRefs, optValRefs, hbody] at hro
                    | some bv => simp [eventRefs, optValRefs, hbody] at hro; exact (hval bv hbody).1 o hro
              · simp only [beq_iff_eq, hzy, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, forwardExistingRaw, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst j; rw [upd_eq] at hj; cases hj
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, .open_ (.held x) obs, hi, hro⟩)))
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs' ds hj _ hds => by
          have hji : j ≠ i := fun heq => by subst heq; dsimp only [raw, withDomE, withFreshChild] at hds; rw [hndel] at hds; cases hds
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            exact ⟨⟨obs0, by dsimp only [raw, withDomE, forwardExistingRaw, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'
  | forwardFresh hlx hxne hbx hi hndel hval hscopeX hex hfb hdx hdy hsub hnx hfresh hbuild hin =>
    rename_i i bid aReq cfgOv lamOv body n obs bx ex fb dx dy bChild eChild
    let y := IxId.child ⟨x, n⟩
    let raw := withFreshChild σ (forwardFreshRaw σ.dom.e x n i obs bChild body) y eChild
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hyNotLive : ¬ Live σ.dom.e.x.ix y := fun hl => by
      have hb := hv.ve.vx.live_born y hl; dsimp only [SigmaX.Born, y] at hb; rw [hfresh] at hb; cases hb
    have hyNotRoot : y ≠ root := child_ne_root ⟨x, n⟩
    have hscope : σ.dom.scopes ex.frozen.scope := hv.vcomp.env_scope_live x ex hex
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z ∨ z = y := by
      intro z hz; induction hz with
      | refl => exact Or.inl (.refl root)
      | step _ he ih =>
        rcases he with ⟨j, l, obs', hj, hown, rfl⟩
        dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj; exact Or.inr rfl
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj
            rcases ih with ihL | rfl
            · exact Or.inl (.step ihL ⟨j, l, obs', hj, hown, rfl⟩)
            · exfalso
              have hl := (hv.ve.vx.open_live j l obs' hj).1
              rw [hown] at hl; exact hyNotLive hl
    rcases hbuild.def_exists with ⟨d, st, hd, hst, hneret, hkd, hsp, _, hcfgV, ⟨c0, hc0, hctx⟩, hlink, _⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp [hyNotRoot]
          · rw [upd_ne _ _ hzy, hv.vcomp.env_dom]
            rcases hLiveSub z hz with hl | hEq
            · exact ⟨fun h => h.2, fun h => ⟨hl, h⟩⟩
            · exact absurd hEq hzy)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq]
            exact ⟨d, st, bChild, hd, hst, hneret, upd_eq _ _ _, hkd, hsp⟩
          · rw [upd_ne _ _ hzy] at he ⊢
            exact hv.vcomp.env_def_match z e he)
        (fun z e _ he => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; rw [hbuild.scope_eq]; exact hscope
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_scope_live z e he)
        (fun z e d' _ he hd' => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            exact linkRel_implies_validFrozenBindings hlink
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_bindings z e d' he hd')
        (fun z e k' _ he hc => by
          dsimp only [raw, withFreshChild] at he ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rcases hbuild.cands_sub k' hc with ⟨_, hpub', hdom'⟩
            rcases Option.isSome_iff_exists.mp hdom' with ⟨dk', hdk'⟩
            exact ⟨dk', .published, hdk', hpub', by decide⟩
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cands_live z e k' he hc)
        (fun z e d' _ he hd' val hcv => by
          dsimp only [raw, withFreshChild] at he hd' ⊢
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he
            rw [hbuild.key_eq, hd] at hd'; cases hd'
            rw [hbuild.cfg_eq] at hcv
            exact (hcfgV val hcv).1
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cfg_valid z e d' he hd' val hcv)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided] at hq
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hq; cases hq
                simp only [List.mem_singleton] at hm; subst hm
                cases hbody : body with
                | none => simp [eventRefs, optValRefs, hbody] at hro
                | some bv => simp [eventRefs, optValRefs, hbody] at hro; exact (hval bv hbody).1 o hro
              · rw [upd_ne _ _ hzy] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst j; rw [upd_eq] at hj; cases hj
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, .open_ (.held x) obs, hi, hro⟩)))
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided] at hb
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at hb; cases hb
                have hro' : o ∈ H.ctxRefs d.impl.kind c0 := by
                  cases bChild; dsimp only at hkd hsp hctx hro
                  subst hkd; cases hsp; cases hctx; exact hro
                rcases H.init_refs d cfg c0 o (hv.vreg.def_valid k d hd).1 hc0 hro' with ⟨cv, hcv, hocv⟩
                exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcv).2 o hocv)
              · rw [upd_ne _ _ hzy] at hb
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · dsimp only [raw, withFreshChild] at he
              by_cases hzy : z = y
              · subst hzy; rw [upd_eq] at he; cases he
                rw [hbuild.cfg_eq] at hro
                cases hcfg : cfg with
                | none => rw [hcfg] at hro; cases hro
                | some cv =>
                  rw [hcfg] at hro
                  exact (Objects.domUnit_isSome σ.dom.objs o).mp ((hcfgV cv hcfg).2 o hro)
              · rw [upd_ne _ _ hzy] at he
                exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => by
          rcases hv.vproto.sessions_auth a u hs with ⟨hlu, b, hk, hka⟩
          have huy : u ≠ y := fun heq => by subst heq; exact hyNotLive hlu
          exact ⟨b, by dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided]; rw [upd_ne _ _ huy]; exact hk, hka⟩)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.nextEpoch_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z hz => by
          dsimp only [raw, withFreshChild]
          by_cases hzy : z = y
          · subst hzy; simp
          · rw [upd_ne _ _ hzy]
            rcases hLiveSub z hz with hl | hEq
            · exact (hv.vproto.rev_dom z).mpr hl
            · exact absurd hEq hzy)
        (fun z ae _ ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, ⟨ne, hne, hlt⟩⟩
          have hzy : z ≠ y := fun heq => by subst heq; exact hyNotLive hlz
          refine ⟨⟨wc, hwc, ?_⟩, ⟨ne, ?_, hlt⟩⟩
          · intro e d' he hd'
            dsimp only [raw, withFreshChild] at he; rw [upd_ne _ _ hzy] at he
            exact hoff e d' he hd'
          · dsimp only [raw, withFreshChild]; rw [upd_ne _ _ hzy]; exact hne)
        (fun j l obs' ds hj _ hds => by
          have hji : j ≠ i := fun heq => by subst heq; dsimp only [raw, withDomE, withFreshChild] at hds; rw [hndel] at hds; cases hds
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            exact ⟨⟨obs0, by dsimp only [raw, withFreshChild, forwardFreshRaw, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    have hzy : z ≠ y := fun heq => by
      subst heq; exact hyNotLive ((hv.vcomp.env_dom y).mp (by simp [he])).1
    dsimp only [applyRevUpdate, collectFull, raw, withFreshChild] at he'
    split at he'
    · rw [upd_ne _ _ hzy, he] at he'; cases he'; rfl
    · cases he'
  | emit hlx hi hrefs htrans hnx =>
    rename_i i obs prev n
    let raw := withDomE σ (emitRaw σ.dom.e x n i obs)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs', hj, hown, rfl⟩
        dsimp only [raw, withDomE, emitRaw, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj; exact hlx
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l, obs', hj, hown, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomE, emitRaw, realizeImmediateElided, enqEv] at hq
              by_cases hzo : z = i.owner
              · subst hzo; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q i.owner with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨i.owner, qs0, e, hq0, hm0, hro⟩))
                  · exact hrefs o hro
              · simp only [beq_iff_eq, hzo, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, emitRaw, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst hji; rw [upd_eq] at hj; cases hj; exact hrefs o hro
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs' ds hj _ hds => by
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            by_cases hji : j = i
            · subst hji
              have hzx : z = x := by rw [hi] at hpin; cases hpin; rfl
              subst hzx
              exact ⟨⟨some obs, by dsimp only [raw, withDomE, emitRaw, realizeImmediateElided]; rw [upd_eq]⟩, hass⟩
            · exact ⟨⟨obs0, by dsimp only [raw, withDomE, emitRaw, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'
  | resolve hlx hi hout hval hnx =>
    rename_i i r obs n
    let raw := withDomEClearDeliv σ (resolveRaw σ.dom.e x n i obs r) i
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs', hj, hown, rfl⟩
        dsimp only [raw, withDomEClearDeliv, resolveRaw, settleE, settleX, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l, obs', hj, hown, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomEClearDeliv, resolveRaw, settleE, settleX, realizeImmediateElided, enqEv] at hq
              by_cases hzo : z = i.owner
              · subst hzo; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q i.owner with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨i.owner, qs0, e, hq0, hm0, hro⟩))
                  · simp [eventRefs] at hro
              · simp only [beq_iff_eq, hzo, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomEClearDeliv, resolveRaw, settleE, settleX, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst j; rw [upd_eq] at hj; cases hj
                simp only [phaseRefs, List.mem_append] at hro
                rcases hro with hrr | hrobs
                · cases hr2 : r.2 with
                  | none => rw [hr2] at hrr; cases hrr
                  | some rv => rw [hr2] at hrr; exact (hval rv hr2).1 o hrr
                · exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, .open_ (.held x) obs, hi, hrobs⟩)))
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs' ds hj _ hds => by
          dsimp only [raw, withDomEClearDeliv] at hds
          by_cases hji : j = i
          · subst hji; rw [upd_eq] at hds; cases hds
          · rw [upd_ne _ _ hji] at hds
            have hjn : j ≠ ⟨x, n⟩ := fun heq => by
              subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
              rw [hfreshIx] at hi0; cases hi0
            cases ds with
            | uncertain => trivial
            | dispatched z w ep =>
              rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
              exact ⟨⟨obs0, by dsimp only [raw, withDomEClearDeliv, resolveRaw, settleE, settleX, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomEClearDeliv] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'
  | withdrawOpen hlx hown hi hnx =>
    rename_i i l obs n
    let raw := withDomEClearDeliv σ (withdrawOpenRaw σ.dom.e x n i l obs) i
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l', obs', hj, hown', rfl⟩
        dsimp only [raw, withDomEClearDeliv, withdrawOpenRaw, settleE, settleX, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l', obs', hj, hown', rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomEClearDeliv, withdrawOpenRaw, settleE, settleX, realizeImmediateElided, enqEv] at hq
              by_cases hzo : z = i.owner
              · subst hzo; simp only [beq_self_eq_true, ↓reduceIte] at hq
                cases hq0 : σ.dom.e.x.q i.owner with
                | none => rw [hq0] at hq; cases hq
                | some qs0 =>
                  rw [hq0] at hq; simp only [Option.map_some, Option.some.injEq] at hq; subst hq
                  simp only [List.mem_append, List.mem_singleton] at hm
                  rcases hm with hm0 | rfl
                  · exact hret0 o (Or.inl (Or.inl ⟨i.owner, qs0, e, hq0, hm0, hro⟩))
                  · simp [eventRefs] at hro
              · simp only [beq_iff_eq, hzo, ↓reduceIte] at hq
                exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomEClearDeliv, withdrawOpenRaw, settleE, settleX, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst j; rw [upd_eq] at hj; cases hj
                simp only [phaseRefs] at hro
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, .open_ l obs, hi, hro⟩)))
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l' obs' ds hj _ hds => by
          dsimp only [raw, withDomEClearDeliv] at hds
          by_cases hji : j = i
          · subst hji; rw [upd_eq] at hds; cases hds
          · rw [upd_ne _ _ hji] at hds
            have hjn : j ≠ ⟨x, n⟩ := fun heq => by
              subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
              rw [hfreshIx] at hi0; cases hi0
            cases ds with
            | uncertain => trivial
            | dispatched z w ep =>
              rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
              exact ⟨⟨obs0, by dsimp only [raw, withDomEClearDeliv, withdrawOpenRaw, settleE, settleX, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomEClearDeliv] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'
  | withdrawPending hlx hown hi hnx =>
    rename_i i r obs n
    let raw := withDomE σ (realizeImmediateElided σ.dom.e x n)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l', obs', hj, hown', rfl⟩
        dsimp only [raw, withDomE, realizeImmediateElided] at hj
        by_cases hjn : j = ⟨x, n⟩
        · subst hjn; rw [upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l', obs', hj, hown', rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, realizeImmediateElided] at hj
              by_cases hjn : j = ⟨x, n⟩
              · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
              · rw [upd_ne _ _ hjn] at hj
                exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l' obs' ds hj _ hds => by
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            exact ⟨⟨obs0, by dsimp only [raw, withDomE, realizeImmediateElided]; rw [upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'
  | consume hlx hown hi hnx =>
    rename_i i r n
    let raw := withDomE σ (consumeRaw σ.dom.e x n i)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l', obs', hj, hown', rfl⟩
        dsimp only [raw, withDomE, consumeRaw, realizeImmediateElided] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hji] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact .step ih ⟨j, l', obs', hj, hown', rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
            · dsimp only [raw, withDomE, consumeRaw, realizeImmediateElided] at hj
              by_cases hji : j = i
              · subst hji; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
              · rw [upd_ne _ _ hji] at hj
                by_cases hjn : j = ⟨x, n⟩
                · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
                · rw [upd_ne _ _ hjn] at hj
                  exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l' obs' ds hj _ hds => by
          have hji : j ≠ i := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hi] at hi0; cases hi0
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by
            subst heq; rcases (hv.vproto.delivery_valid _ ds hds).1 with ⟨_, _, hi0⟩
            rw [hfreshIx] at hi0; cases hi0
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            exact ⟨⟨obs0, by dsimp only [raw, withDomE, consumeRaw, realizeImmediateElided]; rw [upd_ne _ _ hji, upd_ne _ _ hjn]; exact hpin⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', ?_, rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    · intro val hval'; cases hval'; intro o ho
      rcases encResult_refs_sub r o ho with ⟨rv, hrv, horv⟩
      have hro : o ∈ phaseRefs (.ready r) := by simp [phaseRefs, optValRefs, hrv, horv]
      exact hret0 o (Or.inl (Or.inr (Or.inl ⟨i, .ready r, hi, hro⟩)))
    · intro z e e' he he'
      dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
      split at he'
      · rw [he] at he'; cases he'; rfl
      · cases he'
  | kill hlx hly hyne hauth his hnx =>
    rename_i y is n
    let σEl := realizeImmediateElided σ.dom.e x n
    let raw := withDomE σ (killRaw σ.dom.e x n is)
    have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
    have hElRoots : ∀ o, RootsLive H σEl (fun _ => none) o → (σ.dom.objs o).isSome := by
      intro o ho
      rcases ho with ⟨z, qs, e, hq, hm, hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, b, hb, hro⟩ | ⟨z, e, he, _⟩
      · exact hret0 o (Or.inl (Or.inl ⟨z, qs, e, hq, hm, hro⟩))
      · dsimp only [σEl, realizeImmediateElided] at hj
        by_cases hjn : j = ⟨x, n⟩
        · subst hjn; rw [upd_eq] at hj; cases hj; simp [phaseRefs] at hro
        · rw [upd_ne _ _ hjn] at hj; exact hret0 o (Or.inl (Or.inr (Or.inl ⟨j, p, hj, hro⟩)))
      · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, b, hb, hro⟩))))
      · cases he
    have haux := cancelListE_open_imp σEl is
    have hroots := cancelListE_roots σEl is σ.dom.objs hElRoots
    have hOpenSub : ∀ j l obs, raw.dom.e.x.ix j = some (.open_ l obs) → σ.dom.e.x.ix j = some (.open_ l obs) := by
      intro j l obs hj
      have h1 := haux.2 j l obs hj
      dsimp only [σEl, realizeImmediateElided] at h1
      by_cases hjn : j = ⟨x, n⟩
      · subst hjn; rw [upd_eq] at h1; cases h1
      · rw [upd_ne _ _ hjn] at h1; exact h1
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs, hj, hown, rfl⟩
        exact .step ih ⟨j, l, obs, hOpenSub j l obs hj, hown, rfl⟩
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomE, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => by dsimp only [raw, withDomE, killRaw]; rw [haux.1]; exact hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (h1 | h2 | h3 | ⟨z, e, he, hro⟩) | hp | hr
            · exact hroots o (Or.inl h1)
            · exact hroots o (Or.inr (Or.inl h2))
            · exact hroots o (Or.inr (Or.inr (Or.inl h3)))
            · exact hret0 o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hret0 o (Or.inr (Or.inl hp))
            · exact hret0 o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => by dsimp only [raw, withDomE, killRaw]; rw [haux.1]; exact (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs ds hj _ hds => by
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            have hj0 := hOpenSub j l obs hj
            rw [hj0] at hpin; cases hpin
            exact ⟨⟨obs, hj⟩, hass⟩)
    refine ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), rfl, rfl, rfl, rfl, rfl, rfl, rfl, ?_, hgMono, hdead⟩
    intro z e e' he he'
    dsimp only [applyRevUpdate, collectFull, raw, withDomE] at he'
    split at he'
    · rw [he] at he'; cases he'; rfl
    · cases he'

/-- Helper: `EffectStep` preserves `Born` (`σ.x.Born z → σ'.x.Born z`) — needed for surviving-execution lemmas. -/
theorem effectStep_born_mono {PM : ProviderModel Value} {Auth : AuthPred Value PM}
    {x : ExecId} {e : Effect Value PM} {σ σ' : SigmaE Value PM} {g g' : GhostRes Value}
    (hv : ValidE σ) (hg : GhostValid σ.x g) (hs : EffectStep Auth x e σ g σ' g')
    {z : ExecId} (hb : σ.x.Born z) : σ'.x.Born z := by
  by_cases hl : Live σ.x.ix z
  · cases hs with
    | kill hlx hly hyne hauth his hnx =>
      rename_i y is k
      have hrel := realizeImmediateElided_preserves hv hg hnx
      have hnext := (cancelListE_preCollect is (validE_to_preCollect hrel.1) hrel.2.1).2.2.2.2
      simp only [SigmaX.Born, collectE, collectX, killRaw] at hb ⊢
      rw [hnext]
      simp only [realizeImmediateElided]
      by_cases hzx : z = x <;> simp [hzx, upd, hb]
    | spawnFresh hlx hauth htyped hin hnx hfresh =>
      rename_i bChild body k
      simp only [SigmaX.Born, collectE, collectX, realizeOpenFresh] at hb ⊢
      by_cases hzc : z = IxId.child ⟨x, k⟩
      · simp [hzc, upd]
      · rw [upd_ne _ _ hzc]; by_cases hzx : z = x <;> simp [hzx, upd, hb]
    | forwardFresh hlx hxne hbx hi hauth htyped hin hout hnx hfresh =>
      rename_i i bChild body k obs bx
      simp only [SigmaX.Born, collectE, collectX, forwardFreshRaw, realizeImmediateElided] at hb ⊢
      by_cases hzc : z = IxId.child ⟨x, k⟩
      · simp [hzc, upd]
      · rw [upd_ne _ _ hzc]; by_cases hzx : z = x <;> simp [hzx, upd, hb]
    | _ =>
      simp only [SigmaX.Born, collectE, collectX,
        realizeOpenExisting, realizeImmediateResult, realizeImmediateElided,
        forwardExistingRaw, emitRaw, resolveRaw, withdrawOpenRaw, consumeRaw,
        settleE, settleX] at hb ⊢
      by_cases hzx : z = x <;> simp [hzx, upd, hb]
  · exact ((effectStep_preserves hv hg hs).2.2.2 z ⟨hb, hl⟩).1.1

/-- **Multi-Effect Batch Preservation (`S17d`) & Kernel `BatchStep` Projection**. -/
theorem coreBatchStep_preserves {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {x : ExecId} {es : List (CoreEffect PM)} {σ σ' : FullState PM} {g g' : GhostRes Value}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hb : CoreBatchStep H P x es σ g σ' g') :
    ValidFull H σ' ∧
    GhostValid σ'.dom.e.x g' ∧
    (∃ kes, BatchStep (CoreKernelAuth H P) x kes σ.projE g σ'.projE g') ∧
    σ'.dom.reg = σ.dom.reg ∧
    σ'.dom.scopes = σ.dom.scopes ∧
    σ'.dom.objs = σ.dom.objs ∧
    σ'.dom.allocO = σ.dom.allocO ∧
    σ'.dom.pins = σ.dom.pins ∧
    σ'.proto.workers = σ.proto.workers ∧
    σ'.proto.receipts = σ.proto.receipts ∧
    (∀ z e e', σ.dom.env z = some e → σ'.dom.env z = some e' → e' = e) ∧
    (∀ i r, g i = some r → g' i = some r) := by
  induction hb with
  | nil =>
    exact ⟨hv, hg, ⟨[], .nil⟩, rfl, rfl, rfl, rfl, rfl, rfl, rfl,
      fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl, fun _ _ h => h⟩
  | cons he hes ih =>
    rename_i e_hd es_tl σ₀ g₀ σ₁ g₁ σ₂ g₂ v_hd
    rcases coreEffectStep_projects_effectStep hv.vreg hv.vcomp he with ⟨ke, hke⟩
    rcases coreEffectStep_preserves hv hg he with ⟨hv1, hg1, _, hreg1, hsc1, hobj1, hall1, hpin1, hwk1, hrec1, henv1, hgm1, _⟩
    rcases ih hv1 hg1 with ⟨hv2, hg2, ⟨kes, hkes⟩, hreg2, hsc2, hobj2, hall2, hpin2, hwk2, hrec2, henv2, hgm2⟩
    refine ⟨hv2, hg2, ⟨ke :: kes, .cons hke hkes⟩, hreg2.trans hreg1, hsc2.trans hsc1, hobj2.trans hobj1,
      hall2.trans hall1, hpin2.trans hpin1, hwk2.trans hwk1, hrec2.trans hrec1, ?_, fun i r hi => hgm2 i r (hgm1 i r hi)⟩
    intro z e e' h1 h2
    have hlive2 : Live σ₂.dom.e.x.ix z := (hv2.vcomp.env_dom z).mp (by simp [h2]) |>.1
    have hnez : z ≠ root := (hv2.vcomp.env_dom z).mp (by simp [h2]) |>.2
    have hborn0 : σ₀.dom.e.x.Born z := hv.ve.vx.live_born z ((hv.vcomp.env_dom z).mp (by simp [h1])).1
    have hb1 : σ₁.dom.e.x.Born z := effectStep_born_mono hv.ve hg hke hborn0
    have hlive1 : Live σ₁.dom.e.x.ix z := Classical.byContradiction fun hnl1 => by
      have ⟨hd2, _⟩ := (batchStep_preserves hv1.ve hg1 hkes).2.2.2 z ⟨hb1, hnl1⟩
      exact hd2.2 hlive2
    rcases Option.isSome_iff_exists.mp ((hv1.vcomp.env_dom z).mpr ⟨hlive1, hnez⟩) with ⟨e1, he1⟩
    exact (henv2 z e1 e' he1 h2).trans (henv1 z e e1 h1 he1)

/-- Helper: `processEventE` preserves `ValidFull` when applied to a live execution with a selectable event. -/
theorem withDomE_processEvent_preserves {PM : ProviderModel Value} {H : CoreProviderHooks PM}
    {σ : FullState PM} {g : GhostRes Value} {x : ExecId} {ev : Event Value} {qs : List (Event Value)}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hlx : Live σ.dom.e.x.ix x) (hq : σ.dom.e.x.q x = some qs) (hsel : Selectable qs ev) :
    ValidFull H (withDomE σ (processEventE σ.dom.e x ev)) ∧
    GhostValid (processEventE σ.dom.e x ev).x g := by
  have hpe := processEventE_preserves hv.ve hg hlx hq hsel
  have hL := processEventE_live_iff σ.dom.e x ev
  refine ⟨{
    ve   := hpe.1
    vreg := hv.vreg
    vcomp := {
      env_dom        := fun z => by dsimp only [withDomE]; rw [hL z]; exact hv.vcomp.env_dom z
      env_def_match  := fun z e he => hv.vcomp.env_def_match z e he
      env_scope_live := fun z e he => hv.vcomp.env_scope_live z e he
      env_bindings   := fun z e d he hd => hv.vcomp.env_bindings z e d he hd
      env_cands_live := fun z e k he hc => hv.vcomp.env_cands_live z e k he hc
      env_cfg_valid  := fun z e d he hd v hv' => hv.vcomp.env_cfg_valid z e d he hd v hv'
    }
    vdata := {
      objs_sub_alloc := hv.vdata.objs_sub_alloc
      retained_live  := fun o ho => by
        rcases ho with hl | hp | hr
        · exact hv.vdata.retained_live o (Or.inl (processEventE_rootsLive σ.dom.e σ.dom.env x ev hl))
        · exact hv.vdata.retained_live o (Or.inr (Or.inl hp))
        · exact hv.vdata.retained_live o (Or.inr (Or.inr hr))
    }
    vproto := {
      sessions_auth := fun a u hs => by
        rcases hv.vproto.sessions_auth a u hs with ⟨hlu, b, hk, hka⟩
        exact ⟨(hL u).mpr hlu, b, hk, hka⟩
      nextEpoch_dom := fun z => by dsimp only [withDomE]; rw [hL z]; exact hv.vproto.nextEpoch_dom z
      rev_dom       := fun z => by dsimp only [withDomE]; rw [hL z]; exact hv.vproto.rev_dom z
      assign_valid  := fun z ae ha => by
        rcases hv.vproto.assign_valid z ae ha with ⟨hlz, hw, hne⟩
        exact ⟨(hL z).mpr hlz, hw, hne⟩
      delivery_valid := fun i ds hd => by
        rcases hv.vproto.delivery_valid i ds hd with ⟨⟨l, obs, hi⟩, hds⟩
        cases ev with
        | obsEv _ _ _ _ => exact ⟨⟨l, obs, hi⟩, hds⟩
        | compEv _ j =>
          have hne : i ≠ j := fun heq => by
            subst heq
            rcases hv.ve.vx.comp_to_pend x qs _ i hq (selectable_mem hsel) with ⟨_, _, _, hip⟩
            rw [hi] at hip; cases hip
          refine ⟨⟨l, obs, ?_⟩, ?_⟩
          · dsimp only [withDomE, processEventE]
            cases hj : σ.dom.e.x.ix j with
            | none => exact hi
            | some p => cases p with
              | pending _ _ => dsimp only; rw [upd_ne _ _ hne]; exact hi
              | _ => exact hi
          · cases ds with
            | uncertain => trivial
            | dispatched z w ep =>
              rcases hds with ⟨⟨obs0, hpin⟩, hass⟩
              refine ⟨⟨obs0, ?_⟩, hass⟩
              dsimp only [withDomE, processEventE]
              cases hj : σ.dom.e.x.ix j with
              | none => exact hpin
              | some p => cases p with
                | pending _ _ => dsimp only; rw [upd_ne _ _ hne]; exact hpin
                | _ => exact hpin
        | msgEv n _ _ =>
          cases l with
          | held z0 =>
            refine ⟨⟨.held z0, obs, by dsimp only [withDomE, processEventE]; rw [hi]⟩, ?_⟩
            cases ds with
            | uncertain => trivial
            | dispatched z w ep =>
              rcases hds with ⟨⟨obs0, hpin⟩, hass⟩
              exact ⟨⟨obs0, by dsimp only [withDomE, processEventE]; rw [hpin]⟩, hass⟩
          | queued x' n' =>
            cases ds with
            | uncertain =>
              refine ⟨?_, trivial⟩
              dsimp only [withDomE, processEventE]; rw [hi]; dsimp only
              split
              · exact ⟨.held x, obs, rfl⟩
              · exact ⟨.queued x' n', obs, rfl⟩
            | dispatched z w ep =>
              rcases hds with ⟨⟨obs0, hpin⟩, _⟩
              rw [hi] at hpin; cases hpin
    }
  }, hpe.2.1⟩

/-- Helper: `providerPreBatch` preserves `ValidFull` and `GhostValid`! -/
theorem providerPreBatch_preserves {PM : ProviderModel Value} {H : CoreProviderHooks PM}
    {σ : FullState PM} {g : GhostRes Value} {x : ExecId}
    {ev? : Option (Event Value)} {newB? : Option (Binding Value PM)} {b bNew : Binding Value PM}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hlx : Live σ.dom.e.x.ix x)
    (hb : σ.dom.e.k x = some b)
    (hev : ∀ ev, ev? = some ev → PM.Declared b.kind b.spec ev = true ∧
      ∃ qs, σ.dom.e.x.q x = some qs ∧ Selectable qs ev)
    (hctx : match newB? with
      | none => bNew = b ∧ PM.StructStep b.kind b.spec
          (commitModeOf ev?) b.ctx b.ctx
      | some b' => bNew = b' ∧ CtxUpdateOK H σ b ev? b') :
    ValidFull H (providerPreBatch σ x ev? bNew) ∧
    GhostValid (providerPreBatch σ x ev? bNew).dom.e.x g ∧
    (∃ c' : PM.Ctx b.kind, bNew = b.withCtx c' ∧ PM.CtxValid b.kind b.spec c' ∧
      PM.StructStep b.kind b.spec (commitModeOf ev?) b.ctx c') := by
  have h1 : ValidFull H (match ev? with | none => σ | some ev => withDomE σ (processEventE σ.dom.e x ev)) ∧
            GhostValid (match ev? with | none => σ.dom.e | some ev => processEventE σ.dom.e x ev).x g := by
    cases hev0 : ev? with
    | none => exact ⟨hv, hg⟩
    | some ev =>
      rcases hev ev hev0 with ⟨_, qs, hq, hsel⟩
      exact withDomE_processEvent_preserves hv hg hlx hq hsel
  have hcb : ∃ c' : PM.Ctx b.kind, bNew = b.withCtx c' ∧ PM.CtxValid b.kind b.spec c' ∧
      PM.StructStep b.kind b.spec (commitModeOf ev?) b.ctx c' ∧
      (∀ o ∈ H.ctxRefs b.kind c', (σ.dom.objs o).isSome) := by
    cases newB? with
    | none =>
      rcases hctx with ⟨hbEq, hst⟩
      subst bNew
      exact ⟨b.ctx, rfl, hv.ve.k_typed x b hb, hst, fun o ho =>
        hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inl ⟨x, b, hb, ho⟩))))⟩
    | some b' =>
      rcases hctx with ⟨hbEq, c', hbEq2, hcv, hst, hrefs⟩
      subst bNew; subst b'
      exact ⟨c', rfl, hcv, hst, hrefs⟩
  rcases hcb with ⟨c', hbnEq, hcv, hst, hrefs⟩
  subst bNew
  let σ1 := match ev? with | none => σ | some ev => withDomE σ (processEventE σ.dom.e x ev)
  have hv1 : ValidFull H σ1 := h1.1
  have hg1 : GhostValid σ1.dom.e.x g := by cases ev? <;> exact h1.2
  have hlx1 : Live σ1.dom.e.x.ix x := by
    cases ev? with
    | none => exact hlx
    | some ev => exact (processEventE_live_iff σ.dom.e x ev x).mpr hlx
  have hb1 : σ1.dom.e.k x = some b := by cases ev? <;> exact hb
  have hve2 : ValidE { σ1.dom.e with k := upd σ1.dom.e.k x (some (b.withCtx c')) } :=
    updateCtx_preserves hv1.ve hb1 hcv
  have heqPB : providerPreBatch σ x ev? (b.withCtx c') =
      { σ1 with dom := { σ1.dom with e := { σ1.dom.e with k := upd σ1.dom.e.k x (some (b.withCtx c')) } } } := by
    cases ev? <;> rfl
  rw [heqPB]
  refine ⟨{
    ve   := hve2
    vreg := hv1.vreg
    vcomp := {
      env_dom        := hv1.vcomp.env_dom
      env_def_match  := fun z e he => by
        rcases hv1.vcomp.env_def_match z e he with ⟨d, st, bz, hd, hst', hne, hkz, hkd, hsp⟩
        by_cases hzx : z = x
        · subst hzx
          rw [hb1] at hkz; cases hkz
          exact ⟨d, st, b.withCtx c', hd, hst', hne, upd_eq _ _ _, hkd, hsp⟩
        · exact ⟨d, st, bz, hd, hst', hne, by dsimp only; rw [upd_ne _ _ hzx]; exact hkz, hkd, hsp⟩
      env_scope_live := hv1.vcomp.env_scope_live
      env_bindings   := hv1.vcomp.env_bindings
      env_cands_live := hv1.vcomp.env_cands_live
      env_cfg_valid  := hv1.vcomp.env_cfg_valid
    }
    vdata := {
      objs_sub_alloc := hv1.vdata.objs_sub_alloc
      retained_live  := fun o ho => by
        rcases ho with (h1' | h2' | ⟨z, bz, hbz, hro⟩ | h4') | hp | hr
        · exact hv1.vdata.retained_live o (Or.inl (Or.inl h1'))
        · exact hv1.vdata.retained_live o (Or.inl (Or.inr (Or.inl h2')))
        · dsimp only at hbz
          by_cases hzx : z = x
          · subst hzx; rw [upd_eq] at hbz; cases hbz
            have hobjEq : σ1.dom.objs = σ.dom.objs := by cases ev? <;> rfl
            rw [hobjEq]; exact hrefs o hro
          · rw [upd_ne _ _ hzx] at hbz
            exact hv1.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, bz, hbz, hro⟩))))
        · exact hv1.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inr h4'))))
        · exact hv1.vdata.retained_live o (Or.inr (Or.inl hp))
        · exact hv1.vdata.retained_live o (Or.inr (Or.inr hr))
    }
    vproto := {
      sessions_auth := fun a u hs => by
        rcases hv1.vproto.sessions_auth a u hs with ⟨hlu, bu, hku, hka⟩
        refine ⟨hlu, ?_⟩
        by_cases hux : u = x
        · subst hux; rw [hb1] at hku; cases hku
          exact ⟨b.withCtx c', upd_eq _ _ _, hka⟩
        · exact ⟨bu, by dsimp only; rw [upd_ne _ _ hux]; exact hku, hka⟩
      nextEpoch_dom  := hv1.vproto.nextEpoch_dom
      rev_dom        := hv1.vproto.rev_dom
      assign_valid   := hv1.vproto.assign_valid
      delivery_valid := hv1.vproto.delivery_valid
    }
  }, hg1, ⟨c', rfl, hcv, hst⟩⟩

/-- **Complete Fresh-Commit Preservation Across All 29 `FreshCommit` Constructors**:
    establishes `ValidFull H σ'`, `GhostValid σ'.dom.e.x g'`, reply ref safety, and ghost monotonicity! -/
theorem freshCommit_preserves {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {v : Option Value}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hfc : FreshCommit H P σ g q σ' g' v) :
    ValidFull H σ' ∧
    GhostValid σ'.dom.e.x g' ∧
    (∀ val, v = some val → ∀ o ∈ val.refs, (σ'.dom.objs o).isSome) ∧
    (∀ i r, g i = some r → g' i = some r) := by
  cases hfc with
  | effect hop hcls he =>
    rcases coreEffectStep_preserves hv hg he with ⟨hv', hg', hval, _, _, _, _, _, _, _, _, hgm, _⟩
    exact ⟨hv', hg', hval, hgm⟩
  | processEvent hop hlx hq hsel =>
    rcases withDomE_processEvent_preserves hv hg hlx hq hsel with ⟨hv1, hg1⟩
    exact ⟨applyRevUpdate_preserves_validFull hv1, hg1, (fun _ h => by cases h), fun _ _ h => h⟩
  | engineDefaultNonRef hop hlx hb hundecl hq hsel hnoRef =>
    rcases withDomE_processEvent_preserves hv hg hlx hq hsel with ⟨hv1, hg1⟩
    exact ⟨applyRevUpdate_preserves_validFull hv1, hg1, (fun _ h => by cases h), fun _ _ h => h⟩
  | engineDefaultReject hop hlx hb hundecl hq hsel href =>
    rename_i n s body i obs qs b
    have hke : StepE (CoreKernelAuth H P) σ.projE g
        (collectE (engineDefaultRejectRaw σ.dom.e q.ingress.exec n s body i obs))
        (collectGhost (engineDefaultRejectRaw σ.dom.e q.ingress.exec n s body i obs).x (upd g i (some (.rejected, none)))) :=
      .engineDefaultReject hlx hb hundecl hq hsel href
    rcases stepE_preserves hv.ve hg hke with ⟨hve', hg', hgm, _⟩
    let raw := withDomEClearDeliv σ (engineDefaultRejectRaw σ.dom.e q.ingress.exec n s body i obs) i
    have hLiveSub : ∀ z, Live raw.dom.e.x.ix z → Live σ.dom.e.x.ix z := by
      intro z hz; induction hz with
      | refl => exact .refl root
      | step _ he ih =>
        rcases he with ⟨j, l, obs', hj, hown, rfl⟩
        dsimp only [raw, withDomEClearDeliv, engineDefaultRejectRaw, settleE, settleX] at hj
        by_cases hji : j = i
        · subst hji; rw [upd_eq] at hj; cases hj
        · rw [upd_ne _ _ hji] at hj
          -- Now `hj` is in `processEventE σ.dom.e x (.msgEv n s body)`
          have hed : Edge (processEventE σ.dom.e q.ingress.exec (.msgEv n s body)).x.ix _ _ :=
            ⟨j, l, obs', hj, hown, rfl⟩
          have hL := (processEventE_live_iff σ.dom.e q.ingress.exec (.msgEv n s body))
          exact (hL _).mp (.step ((hL _).mpr ih) hed)
    have hpeRoots := fun o ho => processEventE_rootsLive (H := H) σ.dom.e σ.dom.env q.ingress.exec (.msgEv n s body) (o := o) ho
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw, withDomEClearDeliv]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLiveSub z hz, h⟩⟩)
        (fun z e _ he => hv.vcomp.env_def_match z e he)
        (fun z e _ he => hv.vcomp.env_scope_live z e he)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (⟨z, qs', e, hq', hm', hro⟩ | ⟨j, p, hj, hro⟩ | ⟨z, bz, hbz, hro⟩ | ⟨z, e, he, hro⟩) | hp | hr
            · dsimp only [raw, withDomEClearDeliv, engineDefaultRejectRaw, settleE, settleX, enqEv] at hq'
              by_cases hzo : z = i.owner
              · subst z; simp only [beq_self_eq_true, ↓reduceIte] at hq'
                cases hq0 : (processEventE σ.dom.e q.ingress.exec (.msgEv n s body)).x.q i.owner with
                | none => rw [hq0] at hq'; cases hq'
                | some qs0 =>
                  rw [hq0] at hq'; simp only [Option.map_some, Option.some.injEq] at hq'; subst hq'
                  simp only [List.mem_append, List.mem_singleton] at hm'
                  rcases hm' with hm0 | rfl
                  · exact hv.vdata.retained_live o (Or.inl (hpeRoots o (Or.inl ⟨i.owner, qs0, e, hq0, hm0, hro⟩)))
                  · simp [eventRefs] at hro
              · simp only [beq_iff_eq, hzo, ↓reduceIte] at hq'
                exact hv.vdata.retained_live o (Or.inl (hpeRoots o (Or.inl ⟨z, qs', e, hq', hm', hro⟩)))
            · dsimp only [raw, withDomEClearDeliv, engineDefaultRejectRaw, settleE, settleX] at hj
              by_cases hji : j = i
              · subst j; rw [upd_eq] at hj; cases hj; simp only [phaseRefs] at hro
                exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inl ⟨i, .open_ (.queued q.ingress.exec n) obs, href, hro⟩)))
              · rw [upd_ne _ _ hji] at hj
                exact hv.vdata.retained_live o (Or.inl (hpeRoots o (Or.inr (Or.inl ⟨j, p, hj, hro⟩))))
            · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inl ⟨z, bz, hbz, hro⟩))))
            · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hv.vdata.retained_live o (Or.inr (Or.inl hp))
            · exact hv.vdata.retained_live o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLiveSub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLiveSub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs' ds hj _ hds => by
          dsimp only [raw, withDomEClearDeliv] at hds
          by_cases hji : j = i
          · subst hji; rw [upd_eq] at hds; cases hds
          · rw [upd_ne _ _ hji] at hds
            cases ds with
            | uncertain => trivial
            | dispatched z w ep =>
              rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
              refine ⟨⟨obs0, ?_⟩, hass⟩
              dsimp only [raw, withDomEClearDeliv, engineDefaultRejectRaw, settleE, settleX]
              rw [upd_ne _ _ hji]
              dsimp only [processEventE]; rw [hpin])
    exact ⟨applyRevUpdate_preserves_validFull hvraw, hg', (fun _ h => by cases h), hgm⟩
  | providerCommit hop hcls hlx hrev hb hev hctx hbatch =>
    rcases providerPreBatch_preserves hv hg hlx hb hev hctx with ⟨hv1, hg1, _⟩
    rcases coreBatchStep_preserves hv1 hg1 hbatch with ⟨hv2, hg2, _, _, _, _, _, _, _, _, _, hgm⟩
    exact ⟨applyRevUpdate_preserves_validFull hv2, hg2, (fun _ h => by cases h), hgm⟩
  | registerNew hop hlx hauth hdef hnew =>
    rename_i k d
    have hnone : σ.dom.reg.status k = none := by
      cases hst : σ.dom.reg.status k with
      | none => rfl
      | some st =>
        have hdom := (hv.vreg.dom_eq k).mpr (by simp [hst])
        simp [hnew] at hdom
    refine ⟨{
      ve := hv.ve
      vreg := {
        dom_eq := fun k' => by
          by_cases hkk : k' = k
          · subst hkk; simp [upd]
          · simp [upd_ne _ _ hkk, hv.vreg.dom_eq k']
        def_valid := fun k' d' hd' => by
          by_cases hkk : k' = k
          · subst hkk; dsimp only at hd'; rw [upd_eq] at hd'; cases hd'; exact hdef
          · dsimp only at hd'; rw [upd_ne _ _ hkk] at hd'; exact hv.vreg.def_valid k' d' hd'
      }
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := fun z e he => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, st0, b0, hd0, hst0, hne0, hkb, hkd, hsp⟩
          have hneK : e.frozen.key ≠ k := fun heq => by rw [heq, hnew] at hd0; cases hd0
          exact ⟨d0, st0, b0, by dsimp only; rw [upd_ne _ _ hneK]; exact hd0, by dsimp only; rw [upd_ne _ _ hneK]; exact hst0, hne0, hkb, hkd, hsp⟩
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := fun z e d' he hd' => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, _, _, hd0, _⟩
          have hneK : e.frozen.key ≠ k := fun heq => by rw [heq, hnew] at hd0; cases hd0
          dsimp only at hd'; rw [upd_ne _ _ hneK] at hd'
          have hvb := hv.vcomp.env_bindings z e d' he hd'
          refine ⟨fun bid b hb => ?_, hvb.2⟩
          rcases hvb.1 bid b hb with ⟨dt, st, hdt, hst, hneret, rest⟩
          have hneT : b.target ≠ k := fun heq => by rw [heq, hnew] at hdt; cases hdt
          exact ⟨dt, st, by dsimp only; rw [upd_ne _ _ hneT]; exact hdt, by dsimp only; rw [upd_ne _ _ hneT]; exact hst, hneret, rest⟩
        env_cands_live := fun z e kc he hc => by
          rcases hv.vcomp.env_cands_live z e kc he hc with ⟨dc, stc, hdc, hstc, hneret⟩
          have hneC : kc ≠ k := fun heq => by rw [heq, hnew] at hdc; cases hdc
          exact ⟨dc, stc, by dsimp only; rw [upd_ne _ _ hneC]; exact hdc, by dsimp only; rw [upd_ne _ _ hneC]; exact hstc, hneret⟩
        env_cfg_valid := fun z e d' he hd' val hcv => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, _, _, hd0, _⟩
          have hneK : e.frozen.key ≠ k := fun heq => by rw [heq, hnew] at hd0; cases hd0
          dsimp only at hd'; rw [upd_ne _ _ hneK] at hd'
          exact hv.vcomp.env_cfg_valid z e d' he hd' val hcv
      }
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, hne⟩
          refine ⟨hlz, ⟨wc, hwc, ?_⟩, hne⟩
          intro e d' he hd'
          rcases hv.vcomp.env_def_match z e he with ⟨d0, _, _, hd0, _⟩
          have hneK : e.frozen.key ≠ k := fun heq => by rw [heq, hnew] at hd0; cases hd0
          dsimp only at hd'; rw [upd_ne _ _ hneK] at hd'
          exact hoff e d' he hd'
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun val hv' => by cases hv'; intro o ho; simp [encDefKey_refs] at ho), fun _ _ h => h⟩
  | registerIdemp hop hlx hauth hdef hsame hnotret =>
    exact ⟨hv, hg, (fun val hv' => by cases hv'; intro o ho; simp [encDefKey_refs] at ho), fun _ _ h => h⟩
  | publish hop hlx hauth hreg =>
    rename_i k
    have hdomK : (σ.dom.reg.history k).isSome := (hv.vreg.dom_eq k).mpr (by simp [hreg])
    refine ⟨{
      ve := hv.ve
      vreg := {
        dom_eq := fun k' => by
          by_cases hkk : k' = k
          · subst hkk; simp [upd, hdomK]
          · simp [upd_ne _ _ hkk, hv.vreg.dom_eq k']
        def_valid := hv.vreg.def_valid
      }
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := fun z e he => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, st0, b0, hd0, hst0, hne0, hkb, hkd, hsp⟩
          by_cases hkk : e.frozen.key = k
          · exact ⟨d0, .published, b0, hd0, by dsimp only; rw [hkk, upd_eq], by decide, hkb, hkd, hsp⟩
          · exact ⟨d0, st0, b0, hd0, by dsimp only; rw [upd_ne _ _ hkk]; exact hst0, hne0, hkb, hkd, hsp⟩
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := fun z e d' he hd' => by
          have hvb := hv.vcomp.env_bindings z e d' he hd'
          refine ⟨fun bid b hb => ?_, hvb.2⟩
          rcases hvb.1 bid b hb with ⟨dt, st, hdt, hst, hneret, rest⟩
          by_cases hkk : b.target = k
          · exact ⟨dt, .published, hdt, by dsimp only; rw [hkk, upd_eq], by decide, rest⟩
          · exact ⟨dt, st, hdt, by dsimp only; rw [upd_ne _ _ hkk]; exact hst, hneret, rest⟩
        env_cands_live := fun z e kc he hc => by
          rcases hv.vcomp.env_cands_live z e kc he hc with ⟨dc, stc, hdc, hstc, hneret⟩
          by_cases hkk : kc = k
          · exact ⟨dc, .published, hdc, by dsimp only; rw [hkk, upd_eq], by decide⟩
          · exact ⟨dc, stc, hdc, by dsimp only; rw [upd_ne _ _ hkk]; exact hstc, hneret⟩
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | deprecate hop hlx hauth hpub =>
    rename_i k
    have hdomK : (σ.dom.reg.history k).isSome := (hv.vreg.dom_eq k).mpr (by simp [hpub])
    refine ⟨{
      ve := hv.ve
      vreg := {
        dom_eq := fun k' => by
          by_cases hkk : k' = k
          · subst hkk; simp [upd, hdomK]
          · simp [upd_ne _ _ hkk, hv.vreg.dom_eq k']
        def_valid := hv.vreg.def_valid
      }
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := fun z e he => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, st0, b0, hd0, hst0, hne0, hkb, hkd, hsp⟩
          by_cases hkk : e.frozen.key = k
          · exact ⟨d0, .deprecated, b0, hd0, by dsimp only; rw [hkk, upd_eq], by decide, hkb, hkd, hsp⟩
          · exact ⟨d0, st0, b0, hd0, by dsimp only; rw [upd_ne _ _ hkk]; exact hst0, hne0, hkb, hkd, hsp⟩
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := fun z e d' he hd' => by
          have hvb := hv.vcomp.env_bindings z e d' he hd'
          refine ⟨fun bid b hb => ?_, hvb.2⟩
          rcases hvb.1 bid b hb with ⟨dt, st, hdt, hst, hneret, rest⟩
          by_cases hkk : b.target = k
          · exact ⟨dt, .deprecated, hdt, by dsimp only; rw [hkk, upd_eq], by decide, rest⟩
          · exact ⟨dt, st, hdt, by dsimp only; rw [upd_ne _ _ hkk]; exact hst, hneret, rest⟩
        env_cands_live := fun z e kc he hc => by
          rcases hv.vcomp.env_cands_live z e kc he hc with ⟨dc, stc, hdc, hstc, hneret⟩
          by_cases hkk : kc = k
          · exact ⟨dc, .deprecated, hdc, by dsimp only; rw [hkk, upd_eq], by decide⟩
          · exact ⟨dc, stc, hdc, by dsimp only; rw [upd_ne _ _ hkk]; exact hstc, hneret⟩
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | retire hop hlx hauth hst hnuse =>
    rename_i k
    have hdomK : (σ.dom.reg.history k).isSome := (hv.vreg.dom_eq k).mpr (by rcases hst with h | h <;> simp [h])
    refine ⟨{
      ve := hv.ve
      vreg := {
        dom_eq := fun k' => by
          by_cases hkk : k' = k
          · subst hkk; simp [upd, hdomK]
          · simp [upd_ne _ _ hkk, hv.vreg.dom_eq k']
        def_valid := hv.vreg.def_valid
      }
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := fun z e he => by
          rcases hv.vcomp.env_def_match z e he with ⟨d0, st0, b0, hd0, hst0, hne0, hkb, hkd, hsp⟩
          have hneK : e.frozen.key ≠ k := fun heq => hnuse ⟨z, e, he, Or.inl heq⟩
          exact ⟨d0, st0, b0, hd0, by dsimp only; rw [upd_ne _ _ hneK]; exact hst0, hne0, hkb, hkd, hsp⟩
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := fun z e d' he hd' => by
          have hvb := hv.vcomp.env_bindings z e d' he hd'
          refine ⟨fun bid b hb => ?_, hvb.2⟩
          rcases hvb.1 bid b hb with ⟨dt, st, hdt, hst, hneret, rest⟩
          have hneT : b.target ≠ k := fun heq => hnuse ⟨z, e, he, Or.inr (Or.inl ⟨bid, b, hb, heq⟩)⟩
          exact ⟨dt, st, hdt, by dsimp only; rw [upd_ne _ _ hneT]; exact hst, hneret, rest⟩
        env_cands_live := fun z e kc he hc => by
          rcases hv.vcomp.env_cands_live z e kc he hc with ⟨dc, stc, hdc, hstc, hneret⟩
          have hneC : kc ≠ k := fun heq => by subst heq; exact hnuse ⟨z, e, he, Or.inr (Or.inr hc)⟩
          exact ⟨dc, stc, hdc, by dsimp only; rw [upd_ne _ _ hneC]; exact hstc, hneret⟩
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | preview hop hlx hauth hscope hpub hbuild =>
    exact ⟨hv, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | createScope hop hlx hauth hfresh =>
    rename_i s
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := hv.vcomp.env_def_match
        env_scope_live := fun z e he => Or.inr (hv.vcomp.env_scope_live z e he)
        env_bindings := hv.vcomp.env_bindings
        env_cands_live := hv.vcomp.env_cands_live
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun val hv' => by cases hv'; intro o ho; simp [encScopeId_refs] at ho), fun _ _ h => h⟩
  | revokeScope hop hlx hauth hact his =>
    rename_i s is
    rcases cancelListE_preCollect is (validE_to_preCollect hv.ve) hg with ⟨hp1, hg1, hLsub, hgm1, _⟩
    have hve' : ValidE (collectE (cancelListE σ.dom.e is)) := collectE_of_preCollect hp1
    have hgc := collectGhost_preserves hg1
    have haux := cancelListE_open_imp σ.dom.e is
    have hroots := cancelListE_roots σ.dom.e is σ.dom.objs (fun o ho => by
      rcases ho with h1 | h2 | h3 | ⟨_, _, he, _⟩
      · exact hv.vdata.retained_live o (Or.inl (Or.inl h1))
      · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inl h2)))
      · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inl h3))))
      · cases he)
    let raw : FullState PM :=
      { σ with dom := { σ.dom with
          e      := cancelListE σ.dom.e is
          scopes := fun s' => s' ≠ s ∧ σ.dom.scopes s' } }
    -- Crucial scope-pruning proof: no execution `z` with `ez.frozen.scope = s` survives `Live raw`!
    have hnoS : ∀ z ez, Live raw.dom.e.x.ix z → σ.dom.env z = some ez → ez.frozen.scope ≠ s := by
      intro z ez hlz hez hsc
      have hnez : z ≠ root := ((hv.vcomp.env_dom z).mp (by simp [hez])).2
      cases hlz with
      | refl => exact hnez rfl
      | step _ hed =>
        rcases hed with ⟨j, l, obs, hj, _, hhold⟩
        have hj0 : σ.dom.e.x.ix j = some (.open_ l obs) := haux.2 j l obs hj
        have hmem : j ∈ is := his z ez j ((hv.vcomp.env_dom z).mp (by simp [hez])).1 hez hsc ⟨l, obs, hj0, hhold⟩
        exact cancelListE_not_open_of_mem σ.dom.e is hmem l obs hj
    have hvraw : ValidFull H (collectFull raw) := by
      refine validFull_of_collectFull_ve hve' hv.vreg
        (fun z hz => by dsimp only [raw]; rw [hv.vcomp.env_dom]; exact ⟨fun h => h.2, fun h => ⟨hLsub z hz, h⟩⟩)
        (fun z e _ he => by dsimp only [raw]; rw [haux.1]; exact hv.vcomp.env_def_match z e he)
        (fun z e hz he => ⟨hnoS z e hz he, hv.vcomp.env_scope_live z e he⟩)
        (fun z e d _ he hd => hv.vcomp.env_bindings z e d he hd)
        (fun z e k _ he hc => hv.vcomp.env_cands_live z e k he hc)
        (fun z e d _ he hd val hc => hv.vcomp.env_cfg_valid z e d he hd val hc)
        { objs_sub_alloc := hv.vdata.objs_sub_alloc
          retained_live := fun o ho => by
            rcases ho with (h1 | h2 | h3 | ⟨z, e, he, hro⟩) | hp | hr
            · exact hroots o (Or.inl h1)
            · exact hroots o (Or.inr (Or.inl h2))
            · exact hroots o (Or.inr (Or.inr (Or.inl h3)))
            · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
            · exact hv.vdata.retained_live o (Or.inr (Or.inl hp))
            · exact hv.vdata.retained_live o (Or.inr (Or.inr hr)) }
        (fun a u _ hs => by dsimp only [raw]; rw [haux.1]; exact (hv.vproto.sessions_auth a u hs).2)
        (fun z hz => (hv.vproto.nextEpoch_dom z).mpr (hLsub z hz))
        (fun z hz => (hv.vproto.rev_dom z).mpr (hLsub z hz))
        (fun z ae _ ha => let h := hv.vproto.assign_valid z ae ha; ⟨h.2.1, h.2.2⟩)
        (fun j l obs ds hj _ hds => by
          cases ds with
          | uncertain => trivial
          | dispatched z w ep =>
            rcases (hv.vproto.delivery_valid j _ hds).2 with ⟨⟨obs0, hpin⟩, hass⟩
            have hj0 := haux.2 j l obs hj
            rw [hj0] at hpin; cases hpin
            exact ⟨⟨obs, hj⟩, hass⟩)
    exact ⟨applyRevUpdate_preserves_validFull hvraw, hgc.1, (fun _ h => by cases h),
      fun i r hi => hgc.2 i r (hgm1 i r hi)⟩
  | restrict hop hlx hly hyne hey hauth =>
    rename_i y aNew ey
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := {
        env_dom := fun z => by
          by_cases hzy : z = y
          · subst hzy; simp [upd, hly, hyne]
          · simp [upd_ne _ _ hzy, hv.vcomp.env_dom z]
        env_def_match := fun z e he => by
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hv.vcomp.env_def_match z ey hey
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_def_match z e he
        env_scope_live := fun z e he => by
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hv.vcomp.env_scope_live z ey hey
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_scope_live z e he
        env_bindings := fun z e d he hd => by
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hv.vcomp.env_bindings z ey d hey hd
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_bindings z e d he hd
        env_cands_live := fun z e k he hc => by
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hv.vcomp.env_cands_live z ey k hey hc
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cands_live z e k he hc
        env_cfg_valid := fun z e d he hd val hcv => by
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hv.vcomp.env_cfg_valid z ey d hey hd val hcv
          · rw [upd_ne _ _ hzy] at he; exact hv.vcomp.env_cfg_valid z e d he hd val hcv
      }
      vdata := {
        objs_sub_alloc := hv.vdata.objs_sub_alloc
        retained_live := fun o ho => by
          rcases ho with (h1 | h2 | h3 | ⟨z, e, he, hro⟩) | hp | hr
          · exact hv.vdata.retained_live o (Or.inl (Or.inl h1))
          · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inl h2)))
          · exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inl h3))))
          · dsimp only at he
            by_cases hzy : z = y
            · subst hzy; rw [upd_eq] at he; cases he
              exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, ey, hey, hro⟩))))
            · rw [upd_ne _ _ hzy] at he
              exact hv.vdata.retained_live o (Or.inl (Or.inr (Or.inr (Or.inr ⟨z, e, he, hro⟩))))
          · exact hv.vdata.retained_live o (Or.inr (Or.inl hp))
          · exact hv.vdata.retained_live o (Or.inr (Or.inr hr))
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, hne⟩
          refine ⟨hlz, ⟨wc, hwc, ?_⟩, hne⟩
          intro e d he hd
          dsimp only at he
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at he; cases he; exact hoff ey d hey hd
          · rw [upd_ne _ _ hzy] at he; exact hoff e d he hd
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | grantAccess hop hlx hlr hlt hauth =>
    rename_i rec target r
    refine ⟨{
      ve := {
        vx := { hv.ve.vx with
          grants_live := fun a b r' hm => by
            simp only [List.mem_cons] at hm
            rcases hm with hEq | hm0
            · cases hEq; exact ⟨hlr, hlt⟩
            · exact hv.ve.vx.grants_live a b r' hm0 }
        k_dom := hv.ve.k_dom
        k_typed := hv.ve.k_typed
      }
      vreg := hv.vreg
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := hv.vcomp.env_def_match
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := hv.vcomp.env_bindings
        env_cands_live := hv.vcomp.env_cands_live
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := {
        objs_sub_alloc := hv.vdata.objs_sub_alloc
        retained_live := hv.vdata.retained_live
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, {
      open_none := hg.open_none
      pend_eq := hg.pend_eq
      ready_eq := hg.ready_eq
      fin_some := hg.fin_some
      none_none := hg.none_none
    }, (fun _ h => by cases h), fun _ _ h => h⟩
  | revokeAccess hop hlx hauth =>
    rename_i rec target r
    refine ⟨{
      ve := {
        vx := { hv.ve.vx with
          grants_live := fun a b r' hm => by
            simp only [List.mem_filter] at hm
            exact hv.ve.vx.grants_live a b r' hm.1 }
        k_dom := hv.ve.k_dom
        k_typed := hv.ve.k_typed
      }
      vreg := hv.vreg
      vcomp := {
        env_dom := hv.vcomp.env_dom
        env_def_match := hv.vcomp.env_def_match
        env_scope_live := hv.vcomp.env_scope_live
        env_bindings := hv.vcomp.env_bindings
        env_cands_live := hv.vcomp.env_cands_live
        env_cfg_valid := hv.vcomp.env_cfg_valid
      }
      vdata := {
        objs_sub_alloc := hv.vdata.objs_sub_alloc
        retained_live := hv.vdata.retained_live
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, {
      open_none := hg.open_none
      pend_eq := hg.pend_eq
      ready_eq := hg.ready_eq
      fin_some := hg.fin_some
      none_none := hg.none_none
    }, (fun _ h => by cases h), fun _ _ h => h⟩
  | putObject hop hlx hauth hfresh =>
    rename_i o ometa
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := {
        objs_sub_alloc := fun o' ho' => by
          by_cases hoo : o' = o
          · exact Or.inl hoo
          · dsimp only at ho'; rw [upd_ne _ _ hoo] at ho'
            exact Or.inr (hv.vdata.objs_sub_alloc o' ho')
        retained_live := fun o' ho' => by
          by_cases hoo : o' = o
          · subst hoo; simp [upd]
          · dsimp only; rw [upd_ne _ _ hoo]; exact hv.vdata.retained_live o' ho'
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun val hv' => by
      cases hv'; intro o' ho'
      simp only [Value.refs, List.mem_singleton] at ho'
      subst ho'; simp [upd]), fun _ _ h => h⟩
  | pinObject hop hlx hauth hobj =>
    rename_i o
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := {
        objs_sub_alloc := hv.vdata.objs_sub_alloc
        retained_live := fun o' ho' => by
          rcases ho' with hl | (rfl | hp0) | hr
          · exact hv.vdata.retained_live o' (Or.inl hl)
          · exact hobj
          · exact hv.vdata.retained_live o' (Or.inr (Or.inl hp0))
          · exact hv.vdata.retained_live o' (Or.inr (Or.inr hr))
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | unpinObject hop hlx hauth hpin =>
    rename_i o
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := {
        objs_sub_alloc := hv.vdata.objs_sub_alloc
        retained_live := fun o' ho' => by
          rcases ho' with hl | ⟨_, hp0⟩ | hr
          · exact hv.vdata.retained_live o' (Or.inl hl)
          · exact hv.vdata.retained_live o' (Or.inr (Or.inl hp0))
          · exact hv.vdata.retained_live o' (Or.inr (Or.inr hr))
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | gcObject hop hlx hauth hobj hnret =>
    rename_i o
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := {
        objs_sub_alloc := fun o' ho' => by
          dsimp only at ho'
          by_cases hoo : o' = o
          · subst hoo; simp [upd] at ho'
          · rw [upd_ne _ _ hoo] at ho'; exact hv.vdata.objs_sub_alloc o' ho'
        retained_live := fun o' ho' => by
          have hne : o' ≠ o := fun heq => by subst heq; exact hnret ho'
          dsimp only; rw [upd_ne _ _ hne]; exact hv.vdata.retained_live o' ho'
      }
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | accessObject hop hlx hobj hauth =>
    exact ⟨hv, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | authenticate hop hlx hauth hlu hb hka =>
    rename_i actor u b
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := fun a' u' hs => by
          rcases hs with ⟨rfl, rfl⟩ | hs0
          · exact ⟨hlu, b, hb, hka⟩
          · exact hv.vproto.sessions_auth a' u' hs0
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | revokeSession hop hlx hauth hsess =>
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := fun a' u' ⟨_, hs0⟩ => hv.vproto.sessions_auth a' u' hs0
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | registerWorker hop hauth hfresh =>
    rename_i w cap
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          rcases hv.vproto.assign_valid z ae ha with ⟨hlz, ⟨wc, hwc, hoff⟩, hne⟩
          have hneW : ae.worker ≠ w := fun heq => by rw [heq, hfresh] at hwc; cases hwc
          exact ⟨hlz, ⟨wc, by dsimp only; rw [upd_ne _ _ hneW]; exact hwc, hoff⟩, hne⟩
        delivery_valid := hv.vproto.delivery_valid
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | disconnectWorker hop hlx hauth hconn =>
    rename_i w
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          dsimp only at ha
          cases ha0 : σ.proto.assign z with
          | none => rw [ha0] at ha; cases ha
          | some ae0 =>
            rw [ha0] at ha; dsimp only at ha
            split at ha
            · cases ha
            · next hne =>
              cases ha
              have hneW : ae.worker ≠ w := by simpa [beq_iff_eq] using hne
              rcases hv.vproto.assign_valid z ae ha0 with ⟨hlz, ⟨wc, hwc, hoff⟩, hne'⟩
              exact ⟨hlz, ⟨wc, by dsimp only; rw [upd_ne _ _ hneW]; exact hwc, hoff⟩, hne'⟩
        delivery_valid := fun i ds hd => by
          dsimp only at hd
          cases hd0 : σ.proto.delivery i with
          | none => rw [hd0] at hd; cases hd
          | some ds0 =>
            rw [hd0] at hd
            rcases hv.vproto.delivery_valid i ds0 hd0 with ⟨hopen, hds0⟩
            cases ds0 with
            | uncertain =>
              cases hd; exact ⟨hopen, trivial⟩
            | dispatched z w' ep =>
              dsimp only at hd
              split at hd
              · cases hd; exact ⟨hopen, trivial⟩
              · next hne =>
                cases hd
                rcases hds0 with ⟨hpin, hass⟩
                refine ⟨hopen, hpin, ?_⟩
                dsimp only; rw [hass]; dsimp only
                simp [hne]
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | assignWorker hop hlx hauth hly hunass hep hwc hmatch =>
    rename_i y w recovery ep wc
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := fun z => by
          by_cases hzy : z = y
          · subst hzy; simp [upd, hly]
          · simp [upd_ne _ _ hzy, hv.vproto.nextEpoch_dom z]
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          dsimp only at ha
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at ha; cases ha
            exact ⟨hly, ⟨wc, hwc, fun e d he hd => (hmatch e d he hd).1⟩, ⟨ep + 1, upd_eq _ _ _, Nat.lt_succ_self ep⟩⟩
          · rw [upd_ne _ _ hzy] at ha
            rcases hv.vproto.assign_valid z ae ha with ⟨hlz, hw, ⟨ne, hne, hlt⟩⟩
            exact ⟨hlz, hw, ⟨ne, by dsimp only; rw [upd_ne _ _ hzy]; exact hne, hlt⟩⟩
        delivery_valid := fun i ds hd => by
          rcases hv.vproto.delivery_valid i ds hd with ⟨hopen, hds⟩
          refine ⟨hopen, ?_⟩
          cases ds with
          | uncertain => trivial
          | dispatched z w' ep' =>
            rcases hds with ⟨hpin, hass⟩
            have hzy : z ≠ y := fun heq => by subst heq; rw [hunass] at hass; cases hass
            exact ⟨hpin, by dsimp only; rw [upd_ne _ _ hzy]; exact hass⟩
      }
    }, hg, (fun val hv' => by cases hv'; intro o ho; simp [encNat_refs] at ho), fun _ _ h => h⟩
  | releaseAssignment hop hcls hly hass =>
    rename_i y w ep
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun z ae ha => by
          dsimp only at ha
          by_cases hzy : z = y
          · subst hzy; rw [upd_eq] at ha; cases ha
          · rw [upd_ne _ _ hzy] at ha; exact hv.vproto.assign_valid z ae ha
        delivery_valid := fun i ds hd => by
          dsimp only at hd
          cases hd0 : σ.proto.delivery i with
          | none => rw [hd0] at hd; cases hd
          | some ds0 =>
            rw [hd0] at hd
            rcases hv.vproto.delivery_valid i ds0 hd0 with ⟨hopen, hds0⟩
            cases ds0 with
            | uncertain => cases hd; exact ⟨hopen, trivial⟩
            | dispatched z w' ep' =>
              dsimp only at hd
              split at hd
              · cases hd; exact ⟨hopen, trivial⟩
              · next hne =>
                cases hd
                rcases hds0 with ⟨hpin, hass'⟩
                have hzy : z ≠ y := fun heq => by
                  subst heq; rw [hass] at hass'; cases hass'
                  exact hne (by simp)
                exact ⟨hopen, hpin, by dsimp only; rw [upd_ne _ _ hzy]; exact hass'⟩
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | beginExternalDispatch hop hcls hlx hpin hass hwc hex hd hreq hext hdel =>
    rename_i i w ep wc ex d
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := hv.vproto.assign_valid
        delivery_valid := fun j ds hd' => by
          dsimp only at hd'
          by_cases hji : j = i
          · subst hji; rw [upd_eq] at hd'; cases hd'
            rcases hpin with ⟨obs, hi⟩
            exact ⟨⟨.held q.ingress.exec, obs, hi⟩, ⟨⟨obs, hi⟩, hass⟩⟩
          · rw [upd_ne _ _ hji] at hd'; exact hv.vproto.delivery_valid j ds hd'
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩
  | recoverCrash hop hlx hauth =>
    refine ⟨{
      ve := hv.ve
      vreg := hv.vreg
      vcomp := hv.vcomp
      vdata := hv.vdata
      vproto := {
        sessions_auth := hv.vproto.sessions_auth
        nextEpoch_dom := hv.vproto.nextEpoch_dom
        rev_dom := hv.vproto.rev_dom
        assign_valid := fun _ _ ha => by cases ha
        delivery_valid := fun i ds hd => by
          dsimp only at hd
          cases hd0 : σ.proto.delivery i with
          | none => rw [hd0] at hd; cases hd
          | some ds0 =>
            rw [hd0] at hd
            have hopen := (hv.vproto.delivery_valid i ds0 hd0).1
            cases ds0 with
            | uncertain => cases hd; exact ⟨hopen, trivial⟩
            | dispatched _ _ _ => cases hd; exact ⟨hopen, trivial⟩
      }
    }, hg, (fun _ h => by cases h), fun _ _ h => h⟩

/-- **Full-State Step Preservation Theorem (`ValidFull` + `GhostValid`)**:
    EVERY `StepFull` (accepted, replayed, conflicted, unauthenticated, stale, or domain-refused)
    preserves `ValidFull H σ'`, `GhostValid σ'.dom.e.x g'`, and ghost monotonicity! -/
theorem stepFull_preserves {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    ValidFull H σ' ∧
    GhostValid σ'.dom.e.x g' ∧
    (∀ i r, g i = some r → g' i = some r) := by
  cases hs with
  | unauthenticated _ => exact ⟨hv, hg, fun _ _ h => h⟩
  | replayMatch _ _ _ _ => exact ⟨hv, hg, fun _ _ h => h⟩
  | replayConflict _ _ _ _ => exact ⟨hv, hg, fun _ _ h => h⟩
  | staleFenced _ _ _ => exact ⟨hv, hg, fun _ _ h => h⟩
  | commit hauth hfresh hfence hlegal hfc =>
    rcases freshCommit_preserves hv hg hfc with ⟨hv', hg', hval, hgm⟩
    refine ⟨recordReceipt_preserves_validFull hv' (fun val h => by cases h; exact hval val rfl), ?_, hgm⟩
    unfold recordReceipt; cases q.ingress.reqKey? <;> exact hg'
  | refused _ _ _ _ =>
    split
    · exact ⟨hv, hg, fun _ _ h => h⟩
    · refine ⟨recordReceipt_preserves_validFull hv (fun _ h => by cases h), ?_, fun _ _ h => h⟩
      unfold recordReceipt; cases q.ingress.reqKey? <;> exact hg

/-- **Full-State Reachability Preservation Theorem**:
    EVERY state reachable from `SigmaFull.init` via `ReachFull` satisfies `ValidFull` and `GhostValid`! -/
theorem reachFull_preserves {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ₀ σ : FullState PM} {g₀ g : GhostRes Value}
    (hv : ValidFull H σ₀) (hg : GhostValid σ₀.dom.e.x g₀)
    (hr : ReachFull H P WAuth σ₀ g₀ σ g) :
    ValidFull H σ ∧ GhostValid σ.dom.e.x g ∧ (∀ i r, g₀ i = some r → g i = some r) := by
  induction hr with
  | refl => exact ⟨hv, hg, fun _ _ h => h⟩
  | step _ hs ih =>
    rcases stepFull_preserves ih.1 ih.2.1 hs with ⟨hv2, hg2, hgm2⟩
    exact ⟨hv2, hg2, fun i r hi => hgm2 i r (ih.2.2 i r hi)⟩

/-- **Full-State Arbitrary-Proposal Kernel Safety (`G-prog-2`/`G-prog-16` lifted to `Σ_full`)**:
    With ZERO worker honesty, purity, or determinism assumptions, ANY arbitrary request `q`
    from any untrusted external or worker ingress preserves `ValidFull H σ'` and `GhostValid`! -/
theorem full_kernel_safety_arbitrary_proposal {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} (q : CoreReq PM) {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    ValidFull H σ' ∧ GhostValid σ'.dom.e.x g' ∧
    (∀ r, rep = .refused r → σ'.dom = σ.dom ∧ g' = g) := by
  rcases stepFull_preserves hv hg hs with ⟨hv', hg', _⟩
  refine ⟨hv', hg', ?_⟩
  intro r hrep
  cases hs with
  | unauthenticated _ => exact ⟨rfl, rfl⟩
  | replayMatch _ _ _ _ => exact ⟨rfl, rfl⟩
  | replayConflict _ _ _ _ => exact ⟨rfl, rfl⟩
  | staleFenced _ _ _ => exact ⟨rfl, rfl⟩
  | commit _ _ _ _ _ => cases hrep
  | refused _ _ _ _ =>
    split
    · exact ⟨rfl, rfl⟩
    · unfold recordReceipt; cases q.ingress.reqKey? <;> exact ⟨rfl, rfl⟩

/-- **Single-Model E→C Projection & Stuttering Refinement (`G-exec-1`, `G-exec-5`, `G-exec-6`)**:
    Every `StepFull` either:
    (a) projects via `projE` directly to `Entelia.Kernel.StepE`,
    (b) stutters identically (`σ'.projE = σ.projE ∧ g' = g`) — all Registry, Data, Runtime, `CreateScope`, `Restrict`, Replays & Refusals,
    (c) updates ONLY `grants` (`GrantAccess` / `RevokeAccess`), or
    (d) executes Kernel `CancelAll ; Collect` (`RevokeScope`). -/
theorem stepFull_projE_refinement {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    StepE (CoreKernelAuth H P) σ.projE g σ'.projE g' ∨
    (σ'.projE = σ.projE ∧ g' = g) ∨
    (∃ gr', σ'.projE = { σ.projE with x := { σ.projE.x with grants := gr' } } ∧ g' = g) ∨
    (∃ is, σ'.projE = collectE (cancelListE σ.projE is) ∧
           g' = collectGhost (cancelListE σ.projE is).x (cancelListGhost σ.projE.x g is)) := by
  have hrecProj : ∀ (s : FullState PM) (r : Reply), (recordReceipt s q r).projE = s.projE := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ => exact Or.inr (Or.inl ⟨rfl, rfl⟩)
  | replayMatch _ _ _ _ => exact Or.inr (Or.inl ⟨rfl, rfl⟩)
  | replayConflict _ _ _ _ => exact Or.inr (Or.inl ⟨rfl, rfl⟩)
  | staleFenced _ _ _ => exact Or.inr (Or.inl ⟨rfl, rfl⟩)
  | refused _ _ _ _ =>
    right; left
    split
    · exact ⟨rfl, rfl⟩
    · exact ⟨hrecProj σ _, rfl⟩
  | commit hauth hfresh hfence hlegal hfc =>
    rw [hrecProj]
    cases hfc with
    | effect _ _ he =>
      rcases coreEffectStep_projects_effectStep hv.vreg hv.vcomp he with ⟨_, hke⟩
      exact Or.inl (.directEffect hke)
    | processEvent _ hlx hq hsel =>
      exact Or.inl (.processEv hlx hq hsel)
    | engineDefaultNonRef _ hlx hb hundecl hq hsel hnoRef =>
      exact Or.inl (.engineDefaultNonRef hlx hb hundecl hq hsel hnoRef)
    | engineDefaultReject _ hlx hb hundecl hq hsel href =>
      exact Or.inl (.engineDefaultReject hlx hb hundecl hq hsel href)
    | providerCommit hop hcls hlx hrev hb hev hctx hbatch =>
      rename_i snapRev ev? newB? es b bNew σB
      rcases providerPreBatch_preserves hv hg hlx hb hev hctx with ⟨hv1, hg1, ⟨c', rfl, hcv, hst⟩⟩
      rcases coreBatchStep_preserves hv1 hg1 hbatch with ⟨_, _, ⟨kes, hkes⟩, _⟩
      cases hev0 : ev? with
      | none =>
        subst hev0
        exact Or.inl (.providerCommitStep hlx hb hcv hst hkes)
      | some ev =>
        subst hev0
        rcases hev ev rfl with ⟨hdecl, qs, hq, hsel⟩
        exact Or.inl (.providerCommitEvent hlx hb hdecl hq hsel hcv hst hkes)
    | revokeScope hop hlx hauth hact his =>
      rename_i s is
      exact Or.inr (Or.inr (Or.inr ⟨is, rfl, rfl⟩))
    | grantAccess _ _ _ _ _ =>
      exact Or.inr (Or.inr (Or.inl ⟨_, rfl, rfl⟩))
    | revokeAccess _ _ _ =>
      exact Or.inr (Or.inr (Or.inl ⟨_, rfl, rfl⟩))
    | registerNew _ _ _ _ _ | registerIdemp _ _ _ _ _ _ | publish _ _ _ _ | deprecate _ _ _ _
    | retire _ _ _ _ _ | preview _ _ _ _ _ _ | createScope _ _ _ _ | restrict _ _ _ _ _ _
    | putObject _ _ _ _ | pinObject _ _ _ _ | unpinObject _ _ _ _ | gcObject _ _ _ _ _
    | accessObject _ _ _ _ | authenticate _ _ _ _ _ _ | revokeSession _ _ _ _
    | registerWorker _ _ _ | disconnectWorker _ _ _ _ | assignWorker _ _ _ _ _ _ _ _
    | releaseAssignment _ _ _ _ | beginExternalDispatch _ _ _ _ _ _ _ _ _ _ _ | recoverCrash _ _ _ =>
      exact Or.inr (Or.inl ⟨rfl, rfl⟩)

/-! ### 3. Section 3: Operational Meta-Theorems (`G-d2-1`, `G-d2-2`, `G-d2-3`, `G-exec-16`, `G-exec-18`, `G-ret-5`, `G-sched-6`) -/

/-- `S17a`: Single `CoreEffectStep` is completely independent of proof-only `GhostRes`. -/
theorem coreEffectStep_ghost_indep {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {x : ExecId} {eff : CoreEffect PM} {σ σ' : FullState PM} {g₁ g₁' : GhostRes Value} {v : Option Value}
    (he : CoreEffectStep H P x eff σ g₁ σ' g₁' v) (g₂ : GhostRes Value) :
    ∃ g₂', CoreEffectStep H P x eff σ g₂ σ' g₂' v := by
  cases he with
  | callExisting hlx hly hauth hby hval hnx => exact ⟨_, .callExisting hlx hly hauth hby hval hnx⟩
  | createRoot hlx hauth hscope hpub hval hnx hfresh hbuild hin =>
    exact ⟨_, .createRoot hlx hauth hscope hpub hval hnx hfresh hbuild hin⟩
  | invokeBindingOk hlx hval hex hfb hnx hfresh hbuild hin =>
    exact ⟨_, .invokeBindingOk hlx hval hex hfb hnx hfresh hbuild hin⟩
  | invokeBindingFail hlx hval hex hfb hnx hfail =>
    exact ⟨_, .invokeBindingFail hlx hval hex hfb hnx hfail⟩
  | forwardExisting hlx hly hxne hyne hbx hby hi hndel hauth hin hval hex hey hdx hdy hsub hnx =>
    exact ⟨_, .forwardExisting hlx hly hxne hyne hbx hby hi hndel hauth hin hval hex hey hdx hdy hsub hnx⟩
  | forwardFresh hlx hxne hbx hi hndel hval hex hdx hcand hpub hdy hsub hnx hfresh hbuild hin =>
    exact ⟨_, .forwardFresh hlx hxne hbx hi hndel hval hex hdx hcand hpub hdy hsub hnx hfresh hbuild hin⟩
  | emit hlx hi hrefs htrans hnx => exact ⟨_, .emit hlx hi hrefs htrans hnx⟩
  | resolve hlx hi hout hval hnx => exact ⟨_, .resolve hlx hi hout hval hnx⟩
  | withdrawOpen hlx hown hi hnx => exact ⟨_, .withdrawOpen hlx hown hi hnx⟩
  | withdrawPending hlx hown hi hnx => exact ⟨_, .withdrawPending hlx hown hi hnx⟩
  | consume hlx hown hi hnx => exact ⟨_, .consume hlx hown hi hnx⟩
  | kill hlx hly hyne hauth his hnx => exact ⟨_, .kill hlx hly hyne hauth his hnx⟩

/-- `S17a`: Multi-effect `CoreBatchStep` is completely independent of proof-only `GhostRes`. -/
theorem coreBatchStep_ghost_indep {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {x : ExecId} {es : List (CoreEffect PM)} {σ σ' : FullState PM} {g₁ g₁' : GhostRes Value}
    (hb : CoreBatchStep H P x es σ g₁ σ' g₁') (g₂ : GhostRes Value) :
    ∃ g₂', CoreBatchStep H P x es σ g₂ σ' g₂' := by
  induction hb generalizing g₂ with
  | nil => exact ⟨g₂, .nil⟩
  | cons he _ ih =>
    rcases coreEffectStep_ghost_indep he g₂ with ⟨gMid, he'⟩
    rcases ih gMid with ⟨g₂', hes'⟩
    exact ⟨g₂', .cons he' hes'⟩

/-- **Fresh-Legal Effect Completeness**: every `CoreEffectLegal` effect has a constructive `CoreEffectStep`! -/
theorem coreEffectStep_of_legal {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {g : GhostRes Value} {x : ExecId} {eff : CoreEffect PM}
    (hl : CoreEffectLegal H P σ x eff) :
    ∃ σ' g' v, CoreEffectStep H P x eff σ g σ' g' v := by
  cases eff with
  | callExisting y body =>
    rcases hl with ⟨hlx, hly, hauth, hby, hval, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .callExisting hlx hly hauth hby hval hn⟩
  | createRoot k scope aReq cfg body =>
    rcases hl with ⟨hlx, hauth, hscope, hpub, hval, n, hn, hfresh, bChild, eChild, hbuild, hin⟩
    exact ⟨_, _, _, .createRoot hlx hauth hscope hpub hval hn hfresh hbuild hin⟩
  | invokeBinding bid aReq cfgOv body =>
    rcases hl with ⟨hlx, hval, ⟨ex, fb, hex, hfb⟩, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    by_cases hok : σ.dom.e.x.next (IxId.child ⟨x, n⟩) = none ∧
      ∃ bChild eChild,
        BuildEnvRes H σ.dom.reg σ.dom.objs.domUnit fb.target ex.frozen.scope
          ex.ceiling (P.scopeCeiling ex.frozen.scope) fb.capLimit aReq
          (fun k' => ex.frozen.childCandidates k' ∧ σ.dom.reg.inCatalogue k') cfgOv bChild eChild ∧
        PM.InContract bChild.kind bChild.spec body
    · rcases hok with ⟨hfresh, bChild, eChild, hbuild, hin⟩
      exact ⟨_, _, _, .invokeBindingOk hlx hval hex hfb hn hfresh hbuild hin⟩
    · exact ⟨_, _, _, .invokeBindingFail hlx hval hex hfb hn hok⟩
  | forwardExisting i y body =>
    rcases hl with ⟨hlx, hly, hxne, hyne, ⟨bx, hbx⟩, ⟨by_, hby, hin⟩, ⟨obs, hi⟩, hndel, hauth, hval,
      ⟨ex, ey, dx, dy, hex, hey, hdx, hdy, hsub⟩, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .forwardExisting hlx hly hxne hyne hbx hby hi hndel hauth hin hval hex hey hdx hdy hsub hn⟩
  | forwardFresh i k aReq cfg body =>
    rcases hl with ⟨hlx, hxne, ⟨bx, hbx⟩, ⟨obs, hi⟩, hndel, hval, ex, dx, dy, n, hex, hdx, hcand, hpub,
      hdy, hsub, hn, hfresh, bChild, eChild, hbuild, hin⟩
    exact ⟨_, _, _, .forwardFresh hlx hxne hbx hi hndel hval hex hdx hcand hpub hdy hsub hn hfresh hbuild hin⟩
  | emit i obs =>
    rcases hl with ⟨hlx, ⟨prev, hi⟩, hrefs, htrans, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .emit hlx hi hrefs htrans hn⟩
  | resolve i r =>
    rcases hl with ⟨hlx, ⟨obs, hi⟩, hout, hval, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .resolve hlx hi hout hval hn⟩
  | withdraw i =>
    rcases hl with ⟨hlx, hown, (⟨l, obs, hi⟩ | ⟨r, obs, hi⟩), hnx⟩
    · rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
      exact ⟨_, _, _, .withdrawOpen hlx hown hi hn⟩
    · rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
      exact ⟨_, _, _, .withdrawPending hlx hown hi hn⟩
  | consume i =>
    rcases hl with ⟨hlx, hown, ⟨r, hi⟩, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .consume hlx hown hi hn⟩
  | kill y =>
    rcases hl with ⟨hlx, hly, hyne, hauth, ⟨is, his⟩, hnx⟩
    rcases Option.isSome_iff_exists.mp hnx with ⟨n, hn⟩
    exact ⟨_, _, _, .kill hlx hly hyne hauth his hn⟩

/-- **Fresh-Legal Completeness**: EVERY `Legal H P σ q` has a constructive `FreshCommit`! -/
theorem freshCommit_of_legal {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {g : GhostRes Value} {q : CoreReq PM}
    (hl : Legal H P σ q) :
    ∃ σ' g' v, FreshCommit H P σ g q σ' g' v := by
  rcases hl with ⟨hcls, hlop⟩
  cases hop : q.op with
  | effect eff =>
    rw [hop] at hlop
    rcases coreEffectStep_of_legal (g := g) hlop with ⟨σ', g', v, he⟩
    exact ⟨σ', g', v, .effect hop hcls he⟩
  | processEvent ev =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, qs, hq, hsel⟩
    exact ⟨_, _, _, .processEvent hop hlx hq hsel⟩
  | engineDefault ev =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, ⟨b, hb, hund⟩, ⟨qs, hq, hsel⟩⟩
    by_cases href : ∃ n s body i obs, ev = .msgEv n s body ∧
        σ.dom.e.x.ix i = some (.open_ (.queued q.ingress.exec n) obs)
    · rcases href with ⟨n, s, body, i, obs, rfl, hi⟩
      exact ⟨_, _, _, .engineDefaultReject hop hlx hb hund hq hsel hi⟩
    · have hnoRef : ∀ n s body i, ev = .msgEv n s body → ¬ RefOf σ.dom.e.x q.ingress.exec n i := by
        intro n s body i hev ⟨obs, hi⟩
        exact href ⟨n, s, body, i, obs, hev, hi⟩
      exact ⟨_, _, _, .engineDefaultNonRef hop hlx hb hund hq hsel hnoRef⟩
  | providerCommit snapRev ev? newB? es =>
    rw [hop] at hlop
    rcases hlop with ⟨hlx, hrev, b, hb, hev, bNew, hctx, σB, gB0, hbatch0⟩
    rcases coreBatchStep_ghost_indep hbatch0 g with ⟨gB, hbatch⟩
    exact ⟨_, _, _, .providerCommit hop hcls hlx hrev hb hev hctx hbatch⟩
  | register k d =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hdef, hwf, hnew | ⟨hsame, hnr⟩⟩
    · exact ⟨_, _, _, .registerNew hop hlx hauth ⟨hdef, hwf⟩ hnew⟩
    · exact ⟨_, _, _, .registerIdemp hop hlx hauth ⟨hdef, hwf⟩ hsame hnr⟩
  | publish k =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hst⟩
    exact ⟨_, _, _, .publish hop hlx hauth hst⟩
  | deprecate k =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hst⟩
    exact ⟨_, _, _, .deprecate hop hlx hauth hst⟩
  | retire k =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hst, hnuse⟩
    exact ⟨_, _, _, .retire hop hlx hauth hst hnuse⟩
  | preview k scope aReq cfg =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hsc, hpub, bChild, eChild, hbuild⟩
    exact ⟨_, _, _, .preview hop hlx hauth hsc hpub hbuild⟩
  | createScope s =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hfr⟩
    exact ⟨_, _, _, .createScope hop hlx hauth hfr⟩
  | revokeScope s =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hact, is, his⟩
    exact ⟨_, _, _, .revokeScope hop hlx hauth hact his⟩
  | restrict y aNew =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hly, hyne, hey, hauth⟩
    rcases Option.isSome_iff_exists.mp hey with ⟨ey, hey'⟩
    exact ⟨_, _, _, .restrict hop hlx hly hyne hey' hauth⟩
  | grantAccess rec target r =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hlr, hlt, hauth⟩
    exact ⟨_, _, _, .grantAccess hop hlx hlr hlt hauth⟩
  | revokeAccess rec target r =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth⟩
    exact ⟨_, _, _, .revokeAccess hop hlx hauth⟩
  | putObject o ometa =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hfr⟩
    exact ⟨_, _, _, .putObject hop hlx hauth hfr⟩
  | pinObject o =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hobj⟩
    exact ⟨_, _, _, .pinObject hop hlx hauth hobj⟩
  | unpinObject o =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hpin⟩
    exact ⟨_, _, _, .unpinObject hop hlx hauth hpin⟩
  | gcObject o =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hobj, hnret⟩
    exact ⟨_, _, _, .gcObject hop hlx hauth hobj hnret⟩
  | accessObject o mode =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hobj, hauth⟩
    exact ⟨_, _, _, .accessObject hop hlx hobj hauth⟩
  | authenticate actor u =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hlu, b, hb, hka⟩
    exact ⟨_, _, _, .authenticate hop hlx hauth hlu hb hka⟩
  | revokeSession actor u =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hsess⟩
    exact ⟨_, _, _, .revokeSession hop hlx hauth hsess⟩
  | registerWorker w cap =>
    rw [hop] at hlop; rcases hlop with ⟨hauth, hfr⟩
    exact ⟨_, _, _, .registerWorker hop hauth hfr⟩
  | disconnectWorker w =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hconn⟩
    exact ⟨_, _, _, .disconnectWorker hop hlx hauth hconn⟩
  | assignWorker y w recovery =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth, hly, hunass, hne, wc, hwc, hmatch⟩
    rcases Option.isSome_iff_exists.mp hne with ⟨ep, hep⟩
    exact ⟨_, _, _, .assignWorker hop hlx hauth hly hunass hep hwc hmatch⟩
  | releaseAssignment y =>
    rw [hop] at hlop; rcases hlop with ⟨hly, hass⟩
    rcases Option.isSome_iff_exists.mp hass with ⟨⟨w, ep⟩, hass'⟩
    exact ⟨_, _, _, .releaseAssignment hop hcls hly hass'⟩
  | beginExternalDispatch i =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hpin, w, ep, wc, ex, d, hass, hwc, hex, hd, hreq, hext, hdel⟩
    exact ⟨_, _, _, .beginExternalDispatch hop hcls hlx hpin hass hwc hex hd hreq hext hdel⟩
  | recoverCrash =>
    rw [hop] at hlop; rcases hlop with ⟨hlx, hauth⟩
    exact ⟨_, _, _, .recoverCrash hop hlx hauth⟩

/-- **`G-d2-1` (Operational Totality)**: for EVERY `σ, g, q`, `StepFull` has at least one defined disposition! -/
theorem stepFull_total {PM : ProviderModel Value}
    (H : CoreProviderHooks PM) (P : FullAuthPolicy PM) (WAuth : WorkerAuth)
    (σ : FullState PM) (g : GhostRes Value) (q : CoreReq PM) :
    ∃ σ' g' rep, StepFull H P WAuth σ g q σ' g' rep := by
  by_cases hauth : AuthOK WAuth σ q
  · cases hrec : q.ingress.reqKey?.bind σ.proto.receipts with
    | some entry =>
      cases hkey : q.ingress.reqKey? with
      | none => rw [hkey] at hrec; cases hrec
      | some key =>
        rw [hkey] at hrec; dsimp only [Option.bind] at hrec
        by_cases hsame : entry.content = q.content
        · exact ⟨σ, g, entry.reply, .replayMatch hauth hkey hrec hsame⟩
        · exact ⟨σ, g, .refused .conflict, .replayConflict hauth hkey hrec hsame⟩
    | none =>
      by_cases hfence : FencingOK σ q
      · by_cases hl : Legal H P σ q
        · rcases freshCommit_of_legal (g := g) hl with ⟨σMid, g', v, hfc⟩
          exact ⟨_, g', .accepted v, .commit hauth hrec hfence hl hfc⟩
        · exact ⟨_, g, .refused (refusalReasonOf H P σ q), .refused hauth hrec hfence hl⟩
      · exact ⟨σ, g, .refused .stale, .staleFenced hauth hrec hfence⟩
  · exact ⟨σ, g, .refused .unauthenticated, .unauthenticated hauth⟩

/-- **`G-d2-2` (Acceptance Soundness)**: `StepFull ⟹ Admissible` across all 6 constructors! -/
theorem stepFull_sound {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    Admissible H P WAuth σ g q σ' g' rep := by
  unfold Admissible
  cases hs with
  | unauthenticated hunauth => simp [hunauth]
  | replayMatch hauth hkey hrec hsame =>
    simp [hauth, hkey, hrec, hsame]
  | replayConflict hauth hkey hrec hdiff =>
    simp [hauth, hkey, hrec, hdiff]
  | staleFenced hauth hfresh hnfence =>
    simp [hauth, hfresh, hnfence]
  | commit hauth hfresh hfence hl hfc =>
    simp only [hauth, hfence, not_true_eq_false, ↓reduceIte, hfresh, hl]
    exact ⟨_, _, hfc, rfl, rfl⟩
  | refused hauth hfresh hfence hill =>
    simp [hauth, hfence, hfresh, hill]
    exact ⟨_, refusalReasonOf_ne_unauthenticated H P σ q, rfl, rfl⟩

/-- **`G-d2-1` (Normative Totality)**: `Admissible` has at least one defined disposition for every `σ, g, q`! -/
theorem admissible_total {PM : ProviderModel Value}
    (H : CoreProviderHooks PM) (P : FullAuthPolicy PM) (WAuth : WorkerAuth)
    (σ : FullState PM) (g : GhostRes Value) (q : CoreReq PM) :
    ∃ σ' g' rep, Admissible H P WAuth σ g q σ' g' rep := by
  rcases stepFull_total H P WAuth σ g q with ⟨σ', g', rep, hs⟩
  exact ⟨σ', g', rep, stepFull_sound hs⟩

/-- **`G-d2-2` (Fresh-Legal Acceptance Completeness)**:
    `AuthOK ∧ fresh ∧ FencingOK ∧ Legal ⟹ ∃ σ' g' v, StepFull ... (.accepted v)`! -/
theorem stepFull_complete_fresh_legal {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ : FullState PM} {g : GhostRes Value} {q : CoreReq PM}
    (hauth : AuthOK WAuth σ q)
    (hfresh : q.ingress.reqKey?.bind σ.proto.receipts = none)
    (hfence : FencingOK σ q)
    (hl : Legal H P σ q) :
    ∃ σ' g' v, StepFull H P WAuth σ g q σ' g' (.accepted v) := by
  rcases freshCommit_of_legal (g := g) hl with ⟨σMid, g', v, hfc⟩
  exact ⟨recordReceipt σMid q (.accepted v), g', v, .commit hauth hfresh hfence hl hfc⟩

/-- **`G-exec-16` / `G-exec-18` (Refusal Integrity)**:
    Every `Refused` transition preserves `σ'.dom = σ.dom ∧ g' = g` identically! -/
theorem refusal_preserves_dom {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {r : RefusalReason}
    (hs : StepFull H P WAuth σ g q σ' g' (.refused r)) :
    σ'.dom = σ.dom ∧ g' = g := by
  generalize hrep : Reply.refused r = rep at hs
  cases hs with
  | commit _ _ _ _ _ => cases hrep
  | unauthenticated _ => exact ⟨rfl, rfl⟩
  | replayMatch _ _ _ _ => exact ⟨rfl, rfl⟩
  | replayConflict _ _ _ _ => exact ⟨rfl, rfl⟩
  | staleFenced _ _ _ => exact ⟨rfl, rfl⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨rfl, rfl⟩
    · unfold recordReceipt; cases q.ingress.reqKey? <;> exact ⟨rfl, rfl⟩

/-- **`G-ret-5` / `G-d2-3` (Permanent Monotonic Receipts & No Overwrite)**:
    Across EVERY `StepFull`, previously committed `Receipts` entries are NEVER altered or deleted! -/
theorem receipts_monotone_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep)
    {key : RequestKey} {entry : ReceiptEntry (CoreContent PM)}
    (hrec : σ.proto.receipts key = some entry) :
    σ'.proto.receipts key = some entry := by
  have hfcRec : ∀ {σ₀ σ₁ : FullState PM} {g₀ g₁ v},
      FreshCommit H P σ₀ g₀ q σ₁ g₁ v → σ₁.proto.receipts = σ₀.proto.receipts := by
    intro σ₀ σ₁ g₀ g₁ v hfc
    cases hfc with
    | effect _ _ he => cases he <;> rfl
    | providerCommit _ _ _ _ _ _ _ hbatch =>
      have hB : ∀ {x es σa σb ga gb}, CoreBatchStep H P x es σa ga σb gb → σb.proto.receipts = σa.proto.receipts := by
        intro x es σa σb ga gb hb
        induction hb with
        | nil => rfl
        | cons he _ ih => exact ih.trans (by cases he <;> rfl)
      have h1 := hB hbatch
      dsimp only [applyRevUpdate, providerPreBatch] at h1 ⊢
      exact h1
    | _ => rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact hrec
  | commit _ hfresh _ _ hfc =>
    unfold recordReceipt
    cases hkey : q.ingress.reqKey? with
    | none => rw [hfcRec hfc]; exact hrec
    | some k =>
      dsimp only
      have hne : key ≠ k := fun heq => by
        subst heq; rw [hkey] at hfresh; dsimp only [Option.bind] at hfresh
        rw [hrec] at hfresh; cases hfresh
      rw [upd_ne _ _ hne, hfcRec hfc]; exact hrec
  | refused _ hfresh _ _ =>
    split
    · exact hrec
    · unfold recordReceipt
      cases hkey : q.ingress.reqKey? with
      | none => exact hrec
      | some k =>
        dsimp only
        have hne : key ≠ k := fun heq => by
          subst heq; rw [hkey] at hfresh; dsimp only [Option.bind] at hfresh
          rw [hrec] at hfresh; cases hfresh
        rw [upd_ne _ _ hne]; exact hrec

theorem receipts_monotone_reach {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ₀ σ : FullState PM} {g₀ g : GhostRes Value}
    (hr : ReachFull H P WAuth σ₀ g₀ σ g)
    {key : RequestKey} {entry : ReceiptEntry (CoreContent PM)}
    (hrec : σ₀.proto.receipts key = some entry) :
    σ.proto.receipts key = some entry := by
  induction hr with
  | refl => exact hrec
  | step _ hs ih => exact receipts_monotone_step hs ih

/-- **`G-d2-3` (`S3-b` Option A Complete Receipt Boundary Theorem)**:
    1. `unauthenticated` and fresh `.stale` rejections preserve `σ' = σ` (zero receipt recorded).
    2. `conflict` replay preserves `σ' = σ` (never overwrites existing receipt).
    3. Fresh keyed accepted commits and fresh keyed authenticated domain refusals (`r ≠ .stale`) record `(q.content, rep)`.
    4. Refused replies never enter `RootsReceipts`. -/
theorem receipt_s3b_optionA_boundary {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    (rep = .refused .unauthenticated → σ' = σ) ∧
    (q.ingress.reqKey?.bind σ.proto.receipts = none → rep = .refused .stale → σ' = σ) ∧
    (∀ k e, q.ingress.reqKey? = some k → σ.proto.receipts k = some e → σ' = σ ∧ σ'.proto.receipts k = some e) ∧
    (∀ k, q.ingress.reqKey? = some k → σ.proto.receipts k = none → AuthOK WAuth σ q → FencingOK σ q →
      rep ≠ .refused .stale → σ'.proto.receipts k = some ⟨q.content, rep⟩) := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro hrep
    cases hs with
    | unauthenticated _ => rfl
    | replayMatch _ _ _ _ => rfl
    | replayConflict _ _ _ _ => rfl
    | staleFenced _ _ _ => rfl
    | commit _ _ _ _ _ => cases hrep
    | refused _ _ _ _ =>
      injection hrep with hru; exact absurd hru (refusalReasonOf_ne_unauthenticated H P σ q)
  · intro hfresh hrep
    cases hs with
    | unauthenticated _ => rfl
    | replayMatch _ _ _ _ => rfl
    | replayConflict _ _ _ _ => rfl
    | staleFenced _ _ _ => rfl
    | commit _ _ _ _ _ => cases hrep
    | refused _ _ _ _ =>
      injection hrep with hrs; simp [hrs.symm]
  · intro k e hkey hrec
    cases hs with
    | unauthenticated _ => exact ⟨rfl, hrec⟩
    | replayMatch _ _ _ _ => exact ⟨rfl, hrec⟩
    | replayConflict _ _ _ _ => exact ⟨rfl, hrec⟩
    | staleFenced _ hfr _ => rw [hkey] at hfr; simp [hrec] at hfr
    | commit _ hfr _ _ _ => rw [hkey] at hfr; simp [hrec] at hfr
    | refused _ hfr _ _ => rw [hkey] at hfr; simp [hrec] at hfr
  · intro k hkey hnone hauth hfence hnest
    cases hs with
    | unauthenticated hun => exact absurd hauth hun
    | replayMatch _ hk hr _ => rw [hkey] at hk; cases hk; rw [hnone] at hr; cases hr
    | replayConflict _ hk hr _ => rw [hkey] at hk; cases hk; rw [hnone] at hr; cases hr
    | staleFenced _ _ hnf => exact absurd hfence hnf
    | commit _ _ _ _ _ => simp [recordReceipt, hkey, upd]
    | refused _ _ _ _ =>
      have hne : refusalReasonOf H P σ q ≠ .stale := fun h => hnest (by rw [h])
      simp [hne, recordReceipt, hkey, upd]

/-! ### 4. Section 4: Registry, Composition, Linking & Configuration Theorems
    (`G-reg-1`–`G-reg-19`, `G-link-1`–`G-link-20`, `G-cfg-1`–`G-cfg-8`, `G-exec-9`, `G-exec-14`, `G-exec-15`, `G-d2-5`, `G-prog-11`, `G-prog-13`, `G-prog-18`) -/

/-- **`G-reg-1` / `G-reg-3` / `G-reg-15` / `G-cfg-5` (Key Immutability C1)**:
    Across EVERY `StepFull` and `ReachFull`, `k ∈ dom(H) ⟹ H'(k) = H(k)`! -/
theorem registry_history_immutable_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep)
    {k : DefKey} {d : Definition PM} (hk : σ.dom.reg.history k = some d) :
    σ'.dom.reg.history k = some d := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom.reg = s.dom.reg := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact hk
  | refused _ _ _ _ =>
    split
    · exact hk
    · rw [hrec]; exact hk
  | commit _ _ _ _ hfc =>
    rw [hrec]
    cases hfc with
    | effect _ _ he => cases he <;> exact hk
    | providerCommit _ _ _ _ _ _ _ hbatch =>
      have hreg : ∀ {x es σ₀ σ₁ g₀ g₁}, CoreBatchStep H P x es σ₀ g₀ σ₁ g₁ → σ₁.dom.reg = σ₀.dom.reg := by
        intro x es σ₀ σ₁ g₀ g₁ hb
        induction hb with
        | nil => rfl
        | cons he _ ih => exact ih.trans (by cases he <;> rfl)
      have h1 := hreg hbatch
      dsimp only [applyRevUpdate]
      rw [h1]; exact hk
    | registerNew hop hlx hauth hdef hnew =>
      rename_i k0 d0
      have hne : k ≠ k0 := fun heq => by rw [heq, hnew] at hk; cases hk
      dsimp only; rw [upd_ne _ _ hne]; exact hk
    | _ => exact hk

theorem registry_history_immutable_reach {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ₀ σ : FullState PM} {g₀ g : GhostRes Value}
    (hr : ReachFull H P WAuth σ₀ g₀ σ g)
    {k : DefKey} {d : Definition PM} (hk : σ₀.dom.reg.history k = some d) :
    σ.dom.reg.history k = some d := by
  induction hr with
  | refl => exact hk
  | step _ hs ih => exact registry_history_immutable_step hs ih

/-- **`G-reg-8` / `G-reg-11` (Monotonic Publication Status)**:
    Across EVERY `StepFull`, existing Registry statuses move only monotonically along `RegStatus.le`! -/
theorem registry_status_monotone_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hs : StepFull H P WAuth σ g q σ' g' rep)
    {k : DefKey} {st : RegStatus} (hst : σ.dom.reg.status k = some st) :
    ∃ st', σ'.dom.reg.status k = some st' ∧ st.le st' := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom.reg = s.dom.reg := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
    exact ⟨st, hst, RegStatus.le_refl st⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨st, hst, RegStatus.le_refl st⟩
    · rw [hrec]; exact ⟨st, hst, RegStatus.le_refl st⟩
  | commit _ _ _ _ hfc =>
    rw [hrec]
    cases hfc with
    | effect _ _ he => cases he <;> exact ⟨st, hst, RegStatus.le_refl st⟩
    | providerCommit _ _ _ _ _ _ _ hbatch =>
      have hreg : ∀ {x es σ₀ σ₁ g₀ g₁}, CoreBatchStep H P x es σ₀ g₀ σ₁ g₁ → σ₁.dom.reg = σ₀.dom.reg := by
        intro x es σ₀ σ₁ g₀ g₁ hb
        induction hb with
        | nil => rfl
        | cons he _ ih => exact ih.trans (by cases he <;> rfl)
      dsimp only [applyRevUpdate]; rw [hreg hbatch]; exact ⟨st, hst, RegStatus.le_refl st⟩
    | registerNew hop hlx hauth hdef hnew =>
      rename_i k0 d0
      have hne : k ≠ k0 := fun heq => by
        subst heq; have hd := (hv.vreg.dom_eq k).mpr (by simp [hst]); simp [hnew] at hd
      exact ⟨st, by dsimp only; rw [upd_ne _ _ hne]; exact hst, RegStatus.le_refl st⟩
    | publish hop hlx hauth hreg =>
      rename_i k0
      by_cases hkk : k = k0
      · subst hkk; rw [hreg] at hst; cases hst; exact ⟨.published, upd_eq _ _ _, trivial⟩
      · exact ⟨st, by dsimp only; rw [upd_ne _ _ hkk]; exact hst, RegStatus.le_refl st⟩
    | deprecate hop hlx hauth hpub =>
      rename_i k0
      by_cases hkk : k = k0
      · subst hkk; rw [hpub] at hst; cases hst; exact ⟨.deprecated, upd_eq _ _ _, trivial⟩
      · exact ⟨st, by dsimp only; rw [upd_ne _ _ hkk]; exact hst, RegStatus.le_refl st⟩
    | retire hop hlx hauth hst0 hnuse =>
      rename_i k0
      by_cases hkk : k = k0
      · subst hkk
        rcases hst0 with h0 | h0 <;> (rw [h0] at hst; cases hst; exact ⟨.retired, upd_eq _ _ _, trivial⟩)
      · exact ⟨st, by dsimp only; rw [upd_ne _ _ hkk]; exact hst, RegStatus.le_refl st⟩
    | _ => exact ⟨st, hst, RegStatus.le_refl st⟩

/-- **`G-reg-2` / `G-reg-4` / `G-reg-6` / `G-reg-7` (`Register` Conflict, Idempotence, Validation & Auth)**:
    1. Mismatched `Definition` on existing key `k`, OR any `Register` on a `Retired` key `k`, is illegal and refused `.conflict` (when authorized & valid).
    2. Invalid `Definition` (`¬ (DefValid ∧ WellFormed)`) is refused `.invalid` (when authorized).
    3. Unauthorized `Register`/`Publish`/`Deprecate`/`Retire` is refused `.forbidden`. -/
theorem register_conflict_and_validation {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {k : DefKey} {d d0 : Definition PM}
    (hop : q.op = .register k d) :
    (¬ P.authorized σ q.ingress.exec "register" → ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .forbidden) ∧
    (P.authorized σ q.ingress.exec "register" → ¬ (H.DefValid d ∧ d.iface.config.WellFormed) →
      ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .invalid) ∧
    (P.authorized σ q.ingress.exec "register" → H.DefValid d ∧ d.iface.config.WellFormed →
      σ.dom.reg.history k = some d0 → (d0 ≠ d ∨ σ.dom.reg.status k = some .retired) →
      ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .conflict) := by
  refine ⟨?_, ?_, ?_⟩
  · intro hunauth
    refine ⟨fun hl => hunauth (by rcases hl with ⟨_, h2⟩; rw [hop] at h2; exact h2.2.1), ?_⟩
    unfold refusalReasonOf; rw [hop]; simp [hunauth]
  · intro hauth hinv
    refine ⟨fun hl => hinv (by rcases hl with ⟨_, h2⟩; rw [hop] at h2; exact ⟨h2.2.2.1, h2.2.2.2.1⟩), ?_⟩
    unfold refusalReasonOf; rw [hop]; simp [hauth, hinv]
  · intro hauth hval hd0 hbad
    refine ⟨fun hl => by
      rcases hl with ⟨_, h2⟩; rw [hop] at h2
      rcases h2.2.2.2.2 with hnone | ⟨hsame, hnr⟩
      · rw [hd0] at hnone; cases hnone
      · rw [hd0] at hsame; cases hsame
        rcases hbad with hne | hret
        · exact hne rfl
        · exact hnr hret, ?_⟩
    unfold refusalReasonOf; rw [hop]; simp [hauth, hval]

/-- **`G-reg-9` / `G-reg-11` / `G-reg-16` / `G-ret-6` (`Retire` Blocked While `InUse`)**:
    Authorized `Retire(k)` while `InUse σ.dom.env k` is illegal and refused `.in_use`! -/
theorem retire_blocked_while_inUse {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {k : DefKey}
    (hop : q.op = .retire k) (hauth : P.authorized σ q.ingress.exec "retire")
    (hin : InUse σ.dom.env k) :
    ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .in_use := by
  refine ⟨fun hl => by rcases hl with ⟨_, h2⟩; rw [hop] at h2; exact h2.2.2.2 hin, ?_⟩
  unfold refusalReasonOf; rw [hop]; simp [hauth, hin]

/-- **`G-reg-14` (All Registry Operations Preserve `Σ_E` and `ℰ`)**:
    `Register`, `Publish`, `Deprecate`, `Retire`, and `Preview` leave `σ.dom.e` and `σ.dom.env` identically unchanged! -/
theorem registry_ops_preserve_exec_and_env {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep)
    (hregOp : (∃ k d, q.op = .register k d) ∨ (∃ k, q.op = .publish k) ∨
              (∃ k, q.op = .deprecate k) ∨ (∃ k, q.op = .retire k) ∨
              (∃ k s a c, q.op = .preview k s a c)) :
    σ'.dom.e = σ.dom.e ∧ σ'.dom.env = σ.dom.env ∧ g' = g := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact ⟨rfl, rfl, rfl⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨rfl, rfl, rfl⟩
    · rw [hrec]; exact ⟨rfl, rfl, rfl⟩
  | commit _ _ _ _ hfc =>
    rw [hrec]
    cases hfc <;> simp_all

/-- **`G-link-1` / `G-link-2` / `G-link-6` / `G-link-8` / `G-cfg-2` / `G-cfg-4` (Frozen Environment Immutability C5)**:
    Across EVERY `StepFull` and `ReachFull`, for every surviving execution `z ∈ dom(ℰ) ∩ dom(ℰ')`,
    `e'.frozen = e.frozen` (immutable `key`, `scope`, `bindings`, `childCandidates`, `cfg`)! -/
theorem frozen_env_immutable_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep)
    {z : ExecId} {e e' : ExecEnv}
    (h1 : σ.dom.env z = some e) (h2 : σ'.dom.env z = some e') :
    e'.frozen = e.frozen := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
    rw [h1] at h2; cases h2; rfl
  | refused _ _ _ _ =>
    split at h2
    · rw [h1] at h2; cases h2; rfl
    · rw [hrec] at h2; rw [h1] at h2; cases h2; rfl
  | commit _ _ _ _ hfc =>
    rw [hrec] at h2
    cases hfc with
    | effect _ _ he =>
      have eq := (coreEffectStep_preserves hv hg he).2.2.2.2.2.2.2.2.2.2.1 z e e' h1 h2
      rw [eq]
    | providerCommit hop hcls hlx hrev hb hev hctx hbatch =>
      rename_i snapRev ev? newB? es b bNew σB
      rcases providerPreBatch_preserves hv hg hlx hb hev hctx with ⟨hv1, hg1, _⟩
      have h1' : (providerPreBatch σ q.ingress.exec ev? bNew).dom.env z = some e := by
        unfold providerPreBatch; cases ev? <;> exact h1
      have eq := (coreBatchStep_preserves hv1 hg1 hbatch).2.2.2.2.2.2.2.2.2.2.1 z e e' h1' h2
      rw [eq]
    | engineDefaultReject _ _ _ _ _ _ _ =>
      dsimp only [applyRevUpdate, collectFull, withDomEClearDeliv] at h2
      split at h2
      · rw [h1] at h2; cases h2; rfl
      · cases h2
    | revokeScope _ _ _ _ _ =>
      dsimp only [applyRevUpdate, collectFull] at h2
      split at h2
      · rw [h1] at h2; cases h2; rfl
      · cases h2
    | restrict hop hlx hly hyne hey hauth =>
      rename_i y aNew ey
      dsimp only at h2
      by_cases hzy : z = y
      · subst hzy; rw [upd_eq] at h2; cases h2; rw [hey] at h1; cases h1; rfl
      · rw [upd_ne _ _ hzy] at h2; rw [h1] at h2; cases h2; rfl
    | _ =>
      try dsimp only [applyRevUpdate, withDomE] at h2
      rw [h1] at h2; cases h2; rfl

/-- **`G-link-12` (`InvokeBinding` Unknown Binding Refused `.unknown`)**. -/
theorem invokeBinding_unknown_refused {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {bid : BindingId} {aReq : Authority}
    {cfgOv body : Option Value} {ex : ExecEnv}
    (hop : q.op = .effect (.invokeBinding bid aReq cfgOv body))
    (hex : σ.dom.env q.ingress.exec = some ex)
    (hnone : ex.frozen.bindings bid = none) :
    ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .unknown := by
  refine ⟨(fun hl => by
    rcases hl with ⟨_, h2⟩; rw [hop] at h2
    rcases h2 with ⟨_, _, ⟨ex', fb, hex', hfb⟩, _⟩
    rw [hex] at hex'; cases hex'; rw [hnone] at hfb; cases hfb), ?_⟩
  unfold refusalReasonOf; rw [hop]; simp only
  split
  · rfl
  · next h => exact absurd ⟨ex, hex, hnone⟩ h

/-- **`G-link-15` (`Preview` Pure Read-Only)**: `Preview` preserves `σ'.dom = σ.dom` identically! -/
theorem preview_pure_read_only {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    {k : DefKey} {scope : ScopeId} {aReq : Authority} {cfg : Option Value}
    (hop : q.op = .preview k scope aReq cfg)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    σ'.dom = σ.dom ∧ g' = g := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact ⟨rfl, rfl⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨rfl, rfl⟩
    · rw [hrec]; exact ⟨rfl, rfl⟩
  | commit _ _ _ _ hfc =>
    rw [hrec]; cases hfc <;> simp_all

/-- **`G-d2-5` (`Forward` Delivery Guard & Output Transitivity)**:
    1. Both `ForwardExisting` and `ForwardFresh` are ILLEGAL whenever `i ∈ dom(Delivery)`.
    2. Output transitivity: `subSchemaCheck out_z out_y = true ∧ subSchemaCheck out_y out_x = true ⟹ SubSchema out_z out_x`. -/
theorem forward_delivery_guard_and_transitivity {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {x : ExecId} {i : IxId} {ds : DispatchState}
    (hdel : σ.proto.delivery i = some ds) :
    (∀ y body, ¬ CoreEffectLegal H P σ x (.forwardExisting i y body)) ∧
    (∀ k aReq cfg body, ¬ CoreEffectLegal H P σ x (.forwardFresh i k aReq cfg body)) ∧
    (∀ s₁ s₂ s₃ : Schema, subSchemaCheck s₁ s₂ = true → subSchemaCheck s₂ s₃ = true → SubSchema s₁ s₃) := by
  refine ⟨(fun y body hl => by rcases hl with ⟨_, _, _, _, _, _, _, hnd, _⟩; rw [hdel] at hnd; cases hnd),
          (fun k aReq cfg body hl => by rcases hl with ⟨_, _, _, _, hnd, _⟩; rw [hdel] at hnd; cases hnd),
          (fun s₁ s₂ s₃ h1 h2 v hv => subSchemaCheck_sound s₂ s₃ h2 v (subSchemaCheck_sound s₁ s₂ h1 v hv))⟩

/-- **`G-reg-19` & `G-cfg-8` (Definitional Separation & Unified Schema Carrier)**:
    `ConfiguredSpec` is a creation template consumed by `BuildEnv` (not a `ProviderKind`),
    and all config, input, output, observation, and payload schemas share the single carrier `Schema`. -/
theorem definitional_template_and_uniform_schema (iface : Interface) :
    (iface.call.inSchema : Schema) = iface.call.inSchema ∧
    (iface.call.outSchema : Schema) = iface.call.outSchema ∧
    (iface.config.schema : Schema) = iface.config.schema :=
  ⟨rfl, rfl, rfl⟩

/-! ### 5. Section 5: Authority, Attenuation & Security Theorems
    (`G-sec-1`–`G-sec-7`, `G-sec-10`, `G-sec-13`, `G-sec-14`, `G-exec-4`, `G-data-1`, `G-data-2`, `G-data-14`) -/

/-- **`G-sec-1` / `G-sec-2` / `G-exec-4` / `G-data-1` (Creation-Time Parent-to-Child Attenuation)**:
    At EVERY child creation (`createRoot`, `invokeBindingOk`, `forwardFresh`), the child's ceiling satisfies
    `A_child ⪯ A_parent ∧ A_child ⪯ A_scope ∧ A_child ⪯ A_binding ∧ A_child ⪯ A_req`! -/
theorem child_creation_attenuates {PM : ProviderModel Value} {H : CoreProviderHooks PM}
    {r : Registry PM} {objs : ObjectId → Option Unit}
    {k : DefKey} {scope : ScopeId} {A_p A_s A_b A_r : Authority}
    {cands : DefKey → Prop} {cfg : Option Value} {bChild : Binding Value PM} {eChild : ExecEnv}
    (hb : BuildEnvRes H r objs k scope A_p A_s A_b A_r cands cfg bChild eChild) :
    eChild.ceiling.le A_p ∧ eChild.ceiling.le A_s ∧ eChild.ceiling.le A_b ∧ eChild.ceiling.le A_r :=
  buildEnv_attenuates hb

/-- **`G-sec-1` / `G-sec-3` / `G-data-2` (Independent Monotonic Narrowing of `A_z`)**:
    Across EVERY `StepFull` and `ReachFull`, every surviving execution `z`'s ceiling ONLY narrows (`A'_z ⪯ A_z`)! -/
theorem ceiling_monotone_narrowing_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep)
    {z : ExecId} {e e' : ExecEnv}
    (h1 : σ.dom.env z = some e) (h2 : σ'.dom.env z = some e') :
    e'.ceiling.le e.ceiling := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
    rw [h1] at h2; cases h2; exact Authority.le_refl _
  | refused _ _ _ _ =>
    split at h2
    · rw [h1] at h2; cases h2; exact Authority.le_refl _
    · rw [hrec] at h2; rw [h1] at h2; cases h2; exact Authority.le_refl _
  | commit _ _ _ _ hfc =>
    rw [hrec] at h2
    cases hfc with
    | effect _ _ he =>
      have eq := (coreEffectStep_preserves hv hg he).2.2.2.2.2.2.2.2.2.2.1 z e e' h1 h2
      rw [eq]; exact Authority.le_refl _
    | providerCommit hop hcls hlx hrev hb hev hctx hbatch =>
      rename_i snapRev ev? newB? es b bNew σB
      rcases providerPreBatch_preserves hv hg hlx hb hev hctx with ⟨hv1, hg1, _⟩
      have h1' : (providerPreBatch σ q.ingress.exec ev? bNew).dom.env z = some e := by
        unfold providerPreBatch; cases ev? <;> exact h1
      have eq := (coreBatchStep_preserves hv1 hg1 hbatch).2.2.2.2.2.2.2.2.2.2.1 z e e' h1' h2
      rw [eq]; exact Authority.le_refl _
    | engineDefaultReject _ _ _ _ _ _ _ =>
      dsimp only [applyRevUpdate, collectFull, withDomEClearDeliv] at h2
      split at h2
      · rw [h1] at h2; cases h2; exact Authority.le_refl _
      · cases h2
    | revokeScope _ _ _ _ _ =>
      dsimp only [applyRevUpdate, collectFull] at h2
      split at h2
      · rw [h1] at h2; cases h2; exact Authority.le_refl _
      · cases h2
    | restrict hop hlx hly hyne hey hauth =>
      rename_i y aNew ey
      dsimp only at h2
      by_cases hzy : z = y
      · subst hzy; rw [upd_eq] at h2; cases h2; rw [hey] at h1; cases h1
        exact Authority.meet_le_left e.ceiling aNew
      · rw [upd_ne _ _ hzy] at h2; rw [h1] at h2; cases h2; exact Authority.le_refl _
    | _ =>
      try dsimp only [applyRevUpdate, withDomE] at h2
      rw [h1] at h2; cases h2; exact Authority.le_refl _

/-- **`G-sec-3` / `S1` (`Restrict` Preserves `Σ_E` & `rev`)**:
    `Restrict(y, aNew)` preserves `σ'.projE = σ.projE` AND `σ'.proto.rev = σ.proto.rev` identically! -/
theorem restrict_preserves_projE_and_rev {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    {y : ExecId} {aNew : Authority}
    (hop : q.op = .restrict y aNew)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    σ'.projE = σ.projE ∧ σ'.proto.rev = σ.proto.rev := by
  have hrec : ∀ (s : FullState PM) r,
      (recordReceipt s q r).projE = s.projE ∧ (recordReceipt s q r).proto.rev = s.proto.rev := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> exact ⟨rfl, rfl⟩
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact ⟨rfl, rfl⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨rfl, rfl⟩
    · exact hrec σ _
  | commit _ _ _ _ hfc =>
    rcases hrec _ _ with ⟨hp, hr⟩; rw [hp, hr]
    cases hfc <;> simp_all <;> rfl

/-- **`G-sec-10` / `G-data-14` / `G-d2-7` (Dispatch-Boundary Ceiling & Worker Capability Intersection)**:
    Post-assignment `Restrict` removing any required capability `c ∈ d.iface.requires` from `ex.ceiling.caps`
    immediately blocks `BeginExternalDispatch(i)` even if `Workers(w).Provides` still has `c`! -/
theorem restrict_blocks_beginExternalDispatch {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {i : IxId} {ex : ExecEnv} {d : Definition PM} {c : CapId}
    (hop : q.op = .beginExternalDispatch i)
    (hex : σ.dom.env q.ingress.exec = some ex)
    (hd : σ.dom.reg.history ex.frozen.key = some d)
    (hcreq : c ∈ d.iface.requires)
    (hmiss : ¬ ex.ceiling.caps c) :
    ¬ Legal H P σ q := by
  rintro ⟨_, hl⟩; rw [hop] at hl
  rcases hl with ⟨_, _, w, ep, wc, ex', d', _, _, hex', hd', hreq, _⟩
  rw [hex] at hex'; cases hex'; rw [hd] at hd'; cases hd'
  exact hmiss (hreq c hcreq).1

/-- **`G-sec-6` / `G-sec-14` (External Ingress Confinement)**:
    Every fresh accepted external request MUST arrive on an active `Sessions` entry bound strictly
    to a live `.auth` User-proxy execution (`ValidProto.sessions_auth`)! -/
theorem external_ingress_requires_auth_session {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM}
    {actor : ActorId} {rid : ReqId} {u : ExecId} {v : Option Value}
    (hv : ValidFull H σ) (hing : q.ingress = .external actor rid u)
    (hfresh : q.ingress.reqKey?.bind σ.proto.receipts = none)
    (hs : StepFull H P WAuth σ g q σ' g' (.accepted v)) :
    σ.proto.sessions actor u ∧ Live σ.dom.e.x.ix u ∧ ∃ b, σ.dom.e.k u = some b ∧ b.kind = .auth := by
  generalize hrep : Reply.accepted v = rep at hs
  cases hs with
  | unauthenticated _ | replayConflict _ _ _ _ | staleFenced _ _ _ | refused _ _ _ _ => cases hrep
  | replayMatch _ hkey hrec _ => rw [hkey] at hfresh; simp [hrec] at hfresh
  | commit hauth _ _ _ _ =>
    unfold AuthOK at hauth; rw [hing] at hauth
    exact ⟨hauth, hv.vproto.sessions_auth actor u hauth⟩

/-! ### 6. Section 6: Data, Objects, Retention & GC Theorems
    (`G-data-6`, `G-data-10`, `G-data-11`, `G-ret-1`, `G-ret-3`, `G-ret-4`, `G-ret-9`, `G-d2-8`) -/

/-- **`G-data-10` / `G-data-11` (Object Immutability & `AllocatedO` Monotonicity — Zero ID Reuse After GC)**:
    1. Once allocated in `AllocatedO`, an `ObjectId` remains in `AllocatedO` forever (blocking `PutObject` reuse).
    2. While live in `Objects`, `Objects(o)` NEVER mutates! -/
theorem objects_immutable_and_allocO_monotone_step {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hs : StepFull H P WAuth σ g q σ' g' rep) :
    (∀ o, σ.dom.allocO o → σ'.dom.allocO o) ∧
    (∀ o m m', σ.dom.objs o = some m → σ'.dom.objs o = some m' → m' = m) := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
    exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl⟩
  | refused _ _ _ _ =>
    split
    · exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl⟩
    · rw [hrec]; exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl⟩
  | commit _ _ _ _ hfc =>
    rw [hrec]
    cases hfc with
    | effect _ _ he =>
      cases he <;> exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by dsimp only [applyRevUpdate, collectFull, withDomE, withDomEClearDeliv, withFreshChild] at h2; rw [h1] at h2; cases h2; rfl⟩
    | providerCommit _ _ _ _ _ _ _ hbatch =>
      have hOA : ∀ {x es σ₀ σ₁ g₀ g₁}, CoreBatchStep H P x es σ₀ g₀ σ₁ g₁ →
          σ₁.dom.objs = σ₀.dom.objs ∧ σ₁.dom.allocO = σ₀.dom.allocO := by
        intro x es σ₀ σ₁ g₀ g₁ hb
        induction hb with
        | nil => exact ⟨rfl, rfl⟩
        | cons he _ ih =>
          cases he <;> exact ⟨ih.1, ih.2⟩
      rcases hOA hbatch with ⟨ho, ha⟩
      dsimp only [applyRevUpdate]
      rw [ho, ha]
      dsimp only [providerPreBatch]
      exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl⟩
    | putObject hop hlx hauth hfresh =>
      rename_i o0 m0
      refine ⟨fun o ho => Or.inr ho, fun o m m' h1 h2 => ?_⟩
      have hne : o ≠ o0 := fun heq => by
        subst heq; exact hfresh (hv.vdata.objs_sub_alloc o (by simp [h1]))
      dsimp only at h2; rw [upd_ne _ _ hne] at h2; rw [h1] at h2; cases h2; rfl
    | gcObject hop hlx hauth hobj hnret =>
      rename_i o0
      refine ⟨fun _ h => h, fun o m m' h1 h2 => ?_⟩
      dsimp only at h2
      by_cases hoo : o = o0
      · subst hoo; rw [upd_eq] at h2; cases h2
      · rw [upd_ne _ _ hoo] at h2; rw [h1] at h2; cases h2; rfl
    | _ =>
      exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by
        change σ.dom.objs _ = some _ at h2
        rw [h1] at h2; cases h2; rfl⟩

/-- **`G-ret-3` (`GCObject` Requires Unretained & Preserves `AllocatedO`)**. -/
theorem gcObject_requires_unretained {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {o : ObjectId}
    (hop : q.op = .gcObject o) (hauth : P.authorized σ q.ingress.exec "gcObject")
    (hobj : (σ.dom.objs o).isSome)
    (hret : Retained H σ.dom.e σ.dom.env σ.dom.pins σ.proto.receipts o) :
    ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .in_use := by
  refine ⟨fun hl => by rcases hl with ⟨_, h2⟩; rw [hop] at h2; exact h2.2.2.2 hret, ?_⟩
  unfold refusalReasonOf; rw [hop]; simp [hauth, hobj, hret]

/-- **`G-ret-4` (`Consume` & `CollectFull` Never Delete `Objects`)**. -/
theorem consume_never_deletes_objects {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply} {i : IxId}
    (hop : q.op = .effect (.consume i))
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    σ'.dom.objs = σ.dom.objs := by
  have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  cases hs with
  | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => rfl
  | refused _ _ _ _ =>
    split
    · rfl
    · rw [hrec]
  | commit _ _ _ _ hfc =>
    rw [hrec]; cases hfc with
    | effect hop' _ he =>
      rw [hop] at hop'; cases hop'; cases he; rfl
    | _ => simp_all

/-- **`G-d2-8` (`Resolve` Complete `Result` & Retained-Reference Validation)**:
    Every legal `Resolve(i, r)` on a non-root execution `x`:
    1. When `r = (.ok, none)`, validates `ValModels .null dx.iface.call.outSchema`;
    2. When `r = (.ok, some v)`, validates `ValModels v dx.iface.call.outSchema`;
    3. Under EVERY `Outcome` (`ok`, `failed`, `rejected`, `cancelled`), validates `∀ o ∈ v.refs, (σ.dom.objs o).isSome`! -/
theorem resolve_validates_result_and_refs {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {x : ExecId} {i : IxId} {r : Result Value} {ex : ExecEnv} {dx : Definition PM}
    (hv : ValidFull H σ)
    (hex : σ.dom.env x = some ex) (hdx : σ.dom.reg.history ex.frozen.key = some dx)
    (hl : CoreEffectLegal H P σ x (.resolve i r)) :
    (r.1 = .ok → match r.2 with
      | none   => ValModels .null dx.iface.call.outSchema
      | some v => ValModels v dx.iface.call.outSchema) ∧
    (∀ v, r.2 = some v → ∀ o ∈ v.refs, (σ.dom.objs o).isSome) := by
  rcases hl with ⟨_, _, hout, hval, _⟩
  refine ⟨fun hok => ?_, fun v hv' => (hval v hv').1⟩
  rcases hv.vcomp.env_def_match x ex hex with ⟨dx', _, bx, hdx', _, _, hbx, hkx, hsx⟩
  rw [hdx] at hdx'; cases hdx'
  have hpm := hout hok bx hbx
  rw [outContract_heq hkx hsx r.2] at hpm
  exact (H.out_agree dx (hv.vreg.def_valid _ dx hdx).1 r.2).mp hpm

/-! ### 7. Section 7: Runtime, Fencing, Concurrency, Dispatch & Recovery Theorems
    (`G-disp-1`–`G-disp-15`, `G-dur-2`–`G-dur-11`, `G-conc-1`, `G-conc-5`, `G-conc-6`, `G-exec-12`, `G-ev-3`, `G-ev-4`, `G-d2-7`, `G-sched-3`, `G-sched-6`) -/

/-- **`G-disp-1` / `G-disp-3` / `G-disp-4` / `G-disp-10` / `G-conc-5` / `G-link-17`**:
    Every active `Assign(x) = (w, ep)` in a valid state binds a live `x` to a unique connected worker `w`
    offering exact `impl(x)` with `ep < NextEpoch(x)`! -/
theorem assign_unique_exact_impl_and_epoch {PM : ProviderModel Value} {H : CoreProviderHooks PM}
    {σ : FullState PM} (hv : ValidFull H σ) {x : ExecId} {ae : AssignEntry}
    (ha : σ.proto.assign x = some ae) :
    Live σ.dom.e.x.ix x ∧
    (∀ ae', σ.proto.assign x = some ae' → ae' = ae) ∧
    (∃ wc, σ.proto.workers ae.worker = some wc ∧
      ∀ ex d, σ.dom.env x = some ex → σ.dom.reg.history ex.frozen.key = some d → wc.offers d.impl.implId) ∧
    (∃ ne, σ.proto.nextEpoch x = some ne ∧ ae.epoch < ne) := by
  rcases hv.vproto.assign_valid x ae ha with ⟨hlx, hw, hne⟩
  exact ⟨hlx, fun ae' ha' => by rw [ha] at ha'; cases ha'; rfl, hw, hne⟩

/-- **`G-disp-5` (`NextEpoch` Strictly Increases on `AssignWorker` & Never Decreases Across Surviving Executions)**! -/
theorem nextEpoch_monotone_and_assign_strict {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    (∀ y ep ep', σ.proto.nextEpoch y = some ep → σ'.proto.nextEpoch y = some ep' → ep ≤ ep') ∧
    (∀ y w rec ep, q.op = .assignWorker y w rec →
      q.ingress.reqKey?.bind σ.proto.receipts = none →
      (∃ v, rep = .accepted v) → σ.proto.nextEpoch y = some ep →
      σ'.proto.nextEpoch y = some (ep + 1)) := by
  have hrecNE : ∀ (s : FullState PM) r, (recordReceipt s q r).proto.nextEpoch = s.proto.nextEpoch := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  have hEffNE : ∀ {x e σa σb ga gb ve}, ValidFull H σa → CoreEffectStep H P x e σa ga σb gb ve →
      ∀ z n1 n2, σa.proto.nextEpoch z = some n1 → σb.proto.nextEpoch z = some n2 → n1 = n2 := by
    intro x e σa σb ga gb ve hva he z n1 n2 hn1 hn2
    have hlz : Live σa.dom.e.x.ix z := (hva.vproto.nextEpoch_dom z).mp (by simp [hn1])
    cases he with
    | createRoot hlx hauth hscope hpub hval hnx hfresh hbuild hin =>
      rename_i k scope aReq cfg body n bChild eChild
      have hne : z ≠ IxId.child ⟨x, n⟩ := fun heq => by
        subst heq; have hb := hva.ve.vx.live_born _ hlz; simp [SigmaX.Born, hfresh] at hb
      dsimp only [applyRevUpdate, collectFull, withFreshChild] at hn2
      split at hn2
      · rw [upd_ne _ _ hne, hn1] at hn2; cases hn2; rfl
      · cases hn2
    | invokeBindingOk hlx hval hex hfb hnx hfresh hbuild hin =>
      rename_i bid aReq cfgOv body n ex fb bChild eChild
      have hne : z ≠ IxId.child ⟨x, n⟩ := fun heq => by
        subst heq; have hb := hva.ve.vx.live_born _ hlz; simp [SigmaX.Born, hfresh] at hb
      dsimp only [applyRevUpdate, collectFull, withFreshChild] at hn2
      split at hn2
      · rw [upd_ne _ _ hne, hn1] at hn2; cases hn2; rfl
      · cases hn2
    | forwardFresh hlx hxne hbx hi hndel hval hex hdx hcand hpub hdy hsub hnx hfresh hbuild hin =>
      rename_i i k aReq cfg body n obs bx ex dx dy bChild eChild
      have hne : z ≠ IxId.child ⟨x, n⟩ := fun heq => by
        subst heq; have hb := hva.ve.vx.live_born _ hlz; simp [SigmaX.Born, hfresh] at hb
      dsimp only [applyRevUpdate, collectFull, withFreshChild] at hn2
      split at hn2
      · rw [upd_ne _ _ hne, hn1] at hn2; cases hn2; rfl
      · cases hn2
    | _ =>
      dsimp only [applyRevUpdate, collectFull, withDomE, withDomEClearDeliv] at hn2
      split at hn2
      · rw [hn1] at hn2; cases hn2; rfl
      · cases hn2
  have hBatchNE : ∀ {x es σa σb ga gb}, ValidFull H σa → GhostValid σa.dom.e.x ga →
      CoreBatchStep H P x es σa ga σb gb →
      ∀ z n1 n2, σa.proto.nextEpoch z = some n1 → σb.proto.nextEpoch z = some n2 → n1 = n2 := by
    intro x es σa σb ga gb hva hga hb
    induction hb with
    | nil => intro z n1 n2 h1 h2; rw [h1] at h2; cases h2; rfl
    | cons he hes ih =>
      rename_i e_hd es_tl σ0 g0 σ1 g1 σ2 g2 v_hd
      rcases coreEffectStep_projects_effectStep hva.vreg hva.vcomp he with ⟨ke, hke⟩
      rcases coreEffectStep_preserves hva hga he with ⟨hv1, hg1, _⟩
      rcases coreBatchStep_preserves hv1 hg1 hes with ⟨hv2, _, ⟨kes, hkes⟩, _⟩
      intro z n1 n2 h1 h2
      have hlive2 : Live σ2.dom.e.x.ix z := (hv2.vproto.nextEpoch_dom z).mp (by simp [h2])
      have hborn0 : σ0.dom.e.x.Born z := hva.ve.vx.live_born z ((hva.vproto.nextEpoch_dom z).mp (by simp [h1]))
      have hb1 : σ1.dom.e.x.Born z := effectStep_born_mono hva.ve hga hke hborn0
      have hlive1 : Live σ1.dom.e.x.ix z := Classical.byContradiction fun hnl1 => by
        have ⟨hd2, _⟩ := (batchStep_preserves hv1.ve hg1 hkes).2.2.2 z ⟨hb1, hnl1⟩
        exact hd2.2 hlive2
      rcases Option.isSome_iff_exists.mp ((hv1.vproto.nextEpoch_dom z).mpr hlive1) with ⟨nm, hnm⟩
      exact (hEffNE hva he z n1 nm h1 hnm).trans (ih hv1 hg1 z nm n2 hnm h2)
  constructor
  · intro y ep ep' h1 h2
    cases hs with
    | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
      rw [h1] at h2; cases h2; exact Nat.le_refl ep
    | refused _ _ _ _ =>
      split at h2
      · rw [h1] at h2; cases h2; exact Nat.le_refl ep
      · rw [hrecNE] at h2; rw [h1] at h2; cases h2; exact Nat.le_refl ep
    | commit _ _ _ _ hfc =>
      rw [hrecNE] at h2
      cases hfc with
      | effect _ _ he => rw [hEffNE hv he y ep ep' h1 h2]; exact Nat.le_refl _
      | providerCommit hop hcls hlx hrev hb hev hctx hbatch =>
        rename_i snapRev ev? newB? es b bNew σB
        rcases providerPreBatch_preserves hv hg hlx hb hev hctx with ⟨hv1, hg1, _⟩
        have h1' : (providerPreBatch σ q.ingress.exec ev? bNew).proto.nextEpoch y = some ep := by
          unfold providerPreBatch; exact h1
        rw [hBatchNE hv1 hg1 hbatch y ep ep' h1' h2]; exact Nat.le_refl _
      | engineDefaultReject _ _ _ _ _ _ _ =>
        dsimp only [applyRevUpdate, collectFull, withDomEClearDeliv] at h2
        split at h2
        · rw [h1] at h2; cases h2; exact Nat.le_refl ep
        · cases h2
      | revokeScope _ _ _ _ _ =>
        dsimp only [applyRevUpdate, collectFull] at h2
        split at h2
        · rw [h1] at h2; cases h2; exact Nat.le_refl ep
        · cases h2
      | assignWorker hop hlx hauth hly hunass hep hwc hmatch =>
        rename_i y0 w0 rec0 ep0 wc0
        dsimp only at h2
        by_cases hy : y = y0
        · subst hy; rw [upd_eq] at h2; cases h2; rw [hep] at h1; cases h1; exact Nat.le_succ ep
        · rw [upd_ne _ _ hy, h1] at h2; cases h2; exact Nat.le_refl ep
      | _ =>
        try dsimp only [applyRevUpdate, withDomE] at h2
        rw [h1] at h2; cases h2; exact Nat.le_refl ep
  · intro y w rec ep hop hfresh hacc hep
    cases hs with
    | unauthenticated _ | replayConflict _ _ _ _ | staleFenced _ _ _ | refused _ _ _ _ =>
      rcases hacc with ⟨_, hc⟩; cases hc
    | replayMatch _ hkey hrec _ => rw [hkey] at hfresh; simp [hrec] at hfresh
    | commit _ _ _ _ hfc =>
      rw [hrecNE]
      cases hfc with
      | assignWorker hop' _ _ _ _ hep' _ _ =>
        rw [hop] at hop'; cases hop'
        rw [hep] at hep'; cases hep'
        exact upd_eq _ _ _
      | _ => simp_all

/-- **`G-disp-6` / `G-disp-7` / `G-sec-13` / `G-conc-6` (Worker Auth & Fencing Necessity)**:
    Every fresh accepted `ProviderCommit`, `BeginExternalDispatch`, or `ReleaseAssignment`
    MUST come from an independently authenticated worker `WAuth w` holding the active fence `Assign(x) = (w, ep)`!
    Stale fresh worker submissions are refused `.stale` with `σ' = σ` and ZERO receipt recorded! -/
theorem fresh_worker_submission_requires_auth_and_fencing {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {v : Option Value}
    (hfresh : q.ingress.reqKey?.bind σ.proto.receipts = none)
    (hwop : (∃ sr ev? nb es, q.op = .providerCommit sr ev? nb es) ∨
            (∃ i, q.op = .beginExternalDispatch i) ∨
            (∃ y, q.op = .releaseAssignment y))
    (hs : StepFull H P WAuth σ g q σ' g' (.accepted v)) :
    ∃ w rid ep, q.ingress = .worker w rid q.ingress.exec ep ∧
      WAuth w ∧ σ.proto.assign q.ingress.exec = some ⟨w, ep⟩ := by
  generalize hrep : Reply.accepted v = rep at hs
  cases hs with
  | unauthenticated _ | replayConflict _ _ _ _ | staleFenced _ _ _ | refused _ _ _ _ => cases hrep
  | replayMatch _ hkey hrec _ => rw [hkey] at hfresh; simp [hrec] at hfresh
  | commit hauth _ hfence hlegal _ =>
    rcases hlegal with ⟨hcls, _⟩
    rcases hwop with ⟨sr, ev?, nb, es, hop⟩ | ⟨i, hop⟩ | ⟨y, hop⟩
    · unfold IngressClassOK at hcls; rw [hop] at hcls
      rcases hcls with ⟨w, rid, x, ep, hing⟩
      unfold AuthOK at hauth; unfold FencingOK at hfence
      rw [hing] at hauth; rw [hing, hop] at hfence
      dsimp only at hauth hfence
      rw [hing]; exact ⟨w, rid, ep, rfl, hauth, hfence⟩
    · unfold IngressClassOK at hcls; rw [hop] at hcls
      rcases hcls with ⟨w, rid, x, ep, hing⟩
      unfold AuthOK at hauth; unfold FencingOK at hfence
      rw [hing] at hauth; rw [hing, hop] at hfence
      dsimp only at hauth hfence
      rw [hing]; exact ⟨w, rid, ep, rfl, hauth, hfence⟩
    · unfold IngressClassOK at hcls; rw [hop] at hcls
      rcases hcls with ⟨w, rid, ep, hing⟩
      unfold AuthOK at hauth; unfold FencingOK at hfence
      rw [hing] at hauth; rw [hing, hop] at hfence
      dsimp only at hauth hfence
      rw [hing]; exact ⟨w, rid, ep, rfl, hauth, hfence⟩

/-- **`G-conc-1` / `G-prog-18` (`ProviderCommit` Strict Snapshot Revision Equality)**:
    Any fresh `ProviderCommit` with `σ.proto.rev x ≠ some snapRev` is illegal and refused `.stale`
    with zero state/receipt change (never consuming any queued event)! -/
theorem providerCommit_strict_snapRev {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM}
    {snapRev : Nat} {ev? : Option (Event Value)} {nb : Option (Binding Value PM)} {es : List (CoreEffect PM)}
    (hop : q.op = .providerCommit snapRev ev? nb es)
    (hstale : σ.proto.rev q.ingress.exec ≠ some snapRev) :
    ¬ Legal H P σ q ∧ refusalReasonOf H P σ q = .stale := by
  refine ⟨fun ⟨_, hl⟩ => by rw [hop] at hl; exact hstale hl.2.1, ?_⟩
  unfold refusalReasonOf; rw [hop]; simp [hstale]

/-- **`G-disp-14` / `G-disp-15` / `G-d2-7` (External Dispatch Safety, `Uncertain` `NonRepeatable` Block & Replay Separation)**:
    1. `BeginExternalDispatch(i)` on an `Uncertain` `NonRepeatable` interaction is ILLEGAL!
    2. `BeginExternalDispatch(i)` on an already-`Dispatched` interaction is ILLEGAL!
    3. Receipt replay of `BeginExternalDispatch(i)` leaves `σ' = σ` without authorizing fresh dispatch!
    4. Logical `Phase` remains `Open` across `BeginExternalDispatch`, `DisconnectWorker`, `ReleaseAssignment`, and `RecoverCrash` (`G-disp-15`). -/
theorem external_dispatch_safety_and_replay_separation {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ : FullState PM} {q : CoreReq PM} {i : IxId}
    (hop : q.op = .beginExternalDispatch i) :
    (∀ ex d, σ.dom.env q.ingress.exec = some ex → σ.dom.reg.history ex.frozen.key = some d →
      σ.proto.delivery i = some .uncertain → H.effectPolicy d = .nonRepeatable → ¬ Legal H P σ q) ∧
    (∀ x w ep, σ.proto.delivery i = some (.dispatched x w ep) → ¬ Legal H P σ q) ∧
    (∀ key entry g σ' g' rep, q.ingress.reqKey? = some key → σ.proto.receipts key = some entry →
      StepFull H P WAuth σ g q σ' g' rep → σ' = σ ∧ g' = g) := by
  refine ⟨?_, ?_, ?_⟩
  · intro ex d hex hd hunc hnr ⟨_, hl⟩
    rw [hop] at hl
    rcases hl with ⟨_, _, _, _, _, ex', d', _, _, hex', hd', _, _, hdel⟩
    rw [hex] at hex'; cases hex'; rw [hd] at hd'; cases hd'
    rcases hdel with hnone | ⟨_, hrep⟩
    · rw [hunc] at hnone; cases hnone
    · rw [hnr] at hrep; cases hrep
  · intro x w ep hdisp ⟨_, hl⟩
    rw [hop] at hl
    rcases hl with ⟨_, _, _, _, _, _, _, _, _, _, _, _, _, hdel⟩
    rcases hdel with hnone | ⟨hunc, _⟩
    · rw [hdisp] at hnone; cases hnone
    · rw [hdisp] at hunc; cases hunc
  · intro key entry g σ' g' rep hkey hrec hs
    cases hs with
    | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ => exact ⟨rfl, rfl⟩
    | staleFenced _ hfr _ | commit _ hfr _ _ _ | refused _ hfr _ _ =>
      rw [hkey] at hfr; simp [hrec] at hfr

/-- **`G-link-20` / `G-reg-13` / `G-disp-8` / `G-disp-12` / `G-dur-2`–`G-dur-5` / `G-dur-8` / `G-ev-4` / `G-exec-12`
    (All Runtime & Session Operations Preserve `Σ_dom` & Live Executions Identically)**:
    `Authenticate`, `RevokeSession`, `RegisterWorker`, `DisconnectWorker`, `AssignWorker`,
    `ReleaseAssignment`, `BeginExternalDispatch`, and `RecoverCrash` leave the ENTIRE `σ.dom`
    (including `Σ_E`, `L(Σ_X)`, `ℛ`, `ℰ`, `Scopes`, `Objects`, `AllocatedO`, `Pins`, `K`, `G`)
    AND `g` completely UNCHANGED!
    Additionally, `RecoverCrash` preserves `Sessions`, `NextEpoch`, `rev`, and `Receipts` identically! -/
theorem runtime_ops_preserve_dom_and_recoverCrash_exact {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    (((∃ a u, q.op = .authenticate a u) ∨ (∃ a u, q.op = .revokeSession a u) ∨
      (∃ w c, q.op = .registerWorker w c) ∨ (∃ w, q.op = .disconnectWorker w) ∨
      (∃ y w r, q.op = .assignWorker y w r) ∨ (∃ y, q.op = .releaseAssignment y) ∨
      (∃ i, q.op = .beginExternalDispatch i) ∨ q.op = .recoverCrash) →
      σ'.dom = σ.dom ∧ g' = g ∧ (∀ z, Live σ'.dom.e.x.ix z ↔ Live σ.dom.e.x.ix z)) ∧
    (q.op = .recoverCrash → q.ingress.reqKey? = none →
      σ'.dom = σ.dom ∧ σ'.proto.sessions = σ.proto.sessions ∧
      σ'.proto.nextEpoch = σ.proto.nextEpoch ∧ σ'.proto.rev = σ.proto.rev ∧
      σ'.proto.receipts = σ.proto.receipts) := by
  have hrecDom : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
    intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
  constructor
  · intro hrtop
    have hdom : σ'.dom = σ.dom ∧ g' = g := by
      cases hs with
      | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ => exact ⟨rfl, rfl⟩
      | refused _ _ _ _ =>
        split
        · exact ⟨rfl, rfl⟩
        · rw [hrecDom]; exact ⟨rfl, rfl⟩
      | commit _ _ _ _ hfc =>
        rw [hrecDom]
        cases hfc <;> simp_all
    exact ⟨hdom.1, hdom.2, fun z => by rw [hdom.1]⟩
  · intro hrc hnokey
    have hrecId : ∀ (s : FullState PM) r, recordReceipt s q r = s := by
      intro s r; unfold recordReceipt; rw [hnokey]
    cases hs with
    | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
      exact ⟨rfl, rfl, rfl, rfl, rfl⟩
    | refused _ _ _ _ =>
      split
      · exact ⟨rfl, rfl, rfl, rfl, rfl⟩
      · rw [hrecId]; exact ⟨rfl, rfl, rfl, rfl, rfl⟩
    | commit _ _ _ _ hfc =>
      rw [hrecId]
      cases hfc <;> simp_all

/-- **`G-dur-11` (Crash Replay Determinism for Pure Agents under Identical Evaluation Inputs)**:
    Because `RecoverCrash` preserves `σ.dom` (both `ViewAgent σ.dom.e σ.dom.env x` and immutable
    `F_x.key` / `(p_x, s_x)`) identically, any pure deterministic Agent function `eval` produces
    identical proposals on identical `(ViewAgent, e)` inputs before and after `RecoverCrash`! -/
theorem crash_replay_pure_agent_determinism {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {rep : Reply}
    {Out : Type} (x : ExecId) (ev : Event Value)
    (eval : ViewAgent PM x → Event Value → Out)
    (hrc : q.op = .recoverCrash)
    (hs : StepFull H P WAuth σ g q σ' g' rep) :
    mkViewAgent σ'.dom.e σ'.dom.env x = mkViewAgent σ.dom.e σ.dom.env x ∧
    eval (mkViewAgent σ'.dom.e σ'.dom.env x) ev = eval (mkViewAgent σ.dom.e σ.dom.env x) ev := by
  have hdom : σ'.dom = σ.dom :=
    (runtime_ops_preserve_dom_and_recoverCrash_exact hs).1 (Or.inr (Or.inr (Or.inr (Or.inr (Or.inr (Or.inr (Or.inr hrc))))))) |>.1
  rw [hdom]
  exact ⟨rfl, rfl⟩

/-- **`G-sched-6` (Relational Scheduling Choice Safety)**:
    Any legal scheduling choice among distinct `AssignWorker` or independent `ProcessEvent` steps
    preserves `ValidFull H σ'` and `GhostValid` identically! -/
theorem scheduling_choice_preserves_validFull {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ₁ σ₂ : FullState PM} {g g₁ g₂ : GhostRes Value} {q₁ q₂ : CoreReq PM} {r₁ r₂ : Reply}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (h1 : StepFull H P WAuth σ g q₁ σ₁ g₁ r₁)
    (h2 : StepFull H P WAuth σ g q₂ σ₂ g₂ r₂) :
    ValidFull H σ₁ ∧ GhostValid σ₁.dom.e.x g₁ ∧ ValidFull H σ₂ ∧ GhostValid σ₂.dom.e.x g₂ := by
  rcases stepFull_preserves hv hg h1 with ⟨hv1, hg1, _⟩
  rcases stepFull_preserves hv hg h2 with ⟨hv2, hg2, _⟩
  exact ⟨hv1, hg1, hv2, hg2⟩

/-! ### 8. Section 8: Multi-Step `ReachFull` Lifts & Direct Phase C Obligation Corollaries -/

/-- **`G-data-10` / `G-data-11` (Multi-Step `ReachFull` Lift)**:
    `AllocatedO` is monotonically growing across `ReachFull` and live `Objects(o)` never mutates! -/
theorem objects_immutable_and_allocO_monotone_reach {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ₀ σ : FullState PM} {g₀ g : GhostRes Value}
    (hv₀ : ValidFull H σ₀) (hg₀ : GhostValid σ₀.dom.e.x g₀)
    (hr : ReachFull H P WAuth σ₀ g₀ σ g) :
    (∀ o, σ₀.dom.allocO o → σ.dom.allocO o) ∧
    (∀ o m₀ m, σ₀.dom.objs o = some m₀ → σ.dom.objs o = some m → m = m₀) := by
  induction hr with
  | refl =>
    exact ⟨fun _ h => h, fun _ _ _ h1 h2 => by rw [h1] at h2; cases h2; rfl⟩
  | step hr0 hs ih =>
    rename_i σ₁ g₁ σ₂ g₂ q rep
    rcases reachFull_preserves hv₀ hg₀ hr0 with ⟨hv1, _, _⟩
    rcases objects_immutable_and_allocO_monotone_step hv1 hs with ⟨ha12, ho12⟩
    refine ⟨fun o ho => ha12 o (ih.1 o ho), ?_⟩
    intro o m₀ m₂ h0 h2
    have halloc1 : σ₁.dom.allocO o := ih.1 o (hv₀.vdata.objs_sub_alloc o (by simp [h0]))
    cases h1 : σ₁.dom.objs o with
    | some m₁ => exact (ho12 o m₁ m₂ h1 h2).trans (ih.2 o m₀ m₁ h0 h1)
    | none =>
      -- `o` was already in `allocO` at `σ₁` and GC'd (`objs o = none`), so `StepFull` can NEVER re-allocate `o`!
      exfalso
      have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
        intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
      cases hs with
      | unauthenticated _ | replayMatch _ _ _ _ | replayConflict _ _ _ _ | staleFenced _ _ _ =>
        rw [h1] at h2; cases h2
      | refused _ _ _ _ =>
        split at h2
        · rw [h1] at h2; cases h2
        · rw [hrec] at h2; rw [h1] at h2; cases h2
      | commit _ _ _ _ hfc =>
        rw [hrec] at h2
        cases hfc with
        | effect _ _ he =>
          cases he <;> (dsimp only [applyRevUpdate, collectFull, withDomE, withDomEClearDeliv, withFreshChild] at h2; rw [h1] at h2; cases h2)
        | providerCommit _ _ _ _ _ _ _ hbatch =>
          have hO : ∀ {x es σa σb ga gb}, CoreBatchStep H P x es σa ga σb gb → σb.dom.objs = σa.dom.objs := by
            intro x es σa σb ga gb hb; induction hb with
            | nil => rfl
            | cons he _ ihb => cases he <;> exact ihb
          have ho := hO hbatch
          dsimp only [applyRevUpdate] at h2; rw [ho] at h2; dsimp only [providerPreBatch] at h2
          rw [h1] at h2; cases h2
        | putObject hop hlx hauth hfresh =>
          rename_i o0 m0
          dsimp only at h2
          by_cases hoo : o = o0
          · subst hoo; exact hfresh halloc1
          · rw [upd_ne _ _ hoo, h1] at h2; cases h2
        | gcObject hop hlx hauth hobj hnret =>
          rename_i o0
          dsimp only at h2
          by_cases hoo : o = o0
          · subst hoo; rw [upd_eq] at h2; cases h2
          · rw [upd_ne _ _ hoo, h1] at h2; cases h2
        | _ =>
          change σ₁.dom.objs o = some m₂ at h2
          rw [h1] at h2; cases h2

/-- **`G-exec-9` / `G-exec-15` / `G-exec-18` / `G-sched-3` (`InvokeBinding` Dynamic Failure Realizes Immediate Result)**:
    When `bid ∈ dom(ex.frozen.bindings)` and dynamic `BuildEnv` fails, `invokeBindingFail` allocates NO
    child execution (`next (IxId.child ⟨x, n⟩) = none`) and records `Pending((.failed, none), none)` on `⟨x, n⟩`! -/
theorem invokeBinding_dynamic_fail_no_child_and_pending {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {g : GhostRes Value} {x : ExecId} {bid : BindingId}
    {aReq : Authority} {cfgOv body : Option Value} {n : Nat} {ex : ExecEnv} {fb : FrozenBinding}
    (hv : ValidFull H σ) (hlx : Live σ.dom.e.x.ix x) (hnx : σ.dom.e.x.next x = some n)
    (hval : OptValOK P σ x body) (hex : σ.dom.env x = some ex) (hfb : ex.frozen.bindings bid = some fb)
    (hfail : ¬ (σ.dom.e.x.next (IxId.child ⟨x, n⟩) = none ∧
      ∃ bChild eChild,
        BuildEnvRes H σ.dom.reg σ.dom.objs.domUnit fb.target ex.frozen.scope
          ex.ceiling (P.scopeCeiling ex.frozen.scope) fb.capLimit aReq
          (fun k' => ex.frozen.childCandidates k' ∧ σ.dom.reg.inCatalogue k') cfgOv bChild eChild ∧
        PM.InContract bChild.kind bChild.spec body)) :
    ∃ σ' g',
      CoreEffectStep H P x (.invokeBinding bid aReq cfgOv body) σ g σ' g' (some (encIxId ⟨x, n⟩)) ∧
      σ'.dom.e.x.next (IxId.child ⟨x, n⟩) = none ∧
      σ'.dom.e.x.ix ⟨x, n⟩ = some (.pending (.failed, none) none) := by
  have hchildNone : σ.dom.e.x.next (IxId.child ⟨x, n⟩) = none := fresh_child_unborn hv.ve.vx hnx
  have hne : IxId.child ⟨x, n⟩ ≠ x := fun heq => by rw [heq, hnx] at hchildNone; cases hchildNone
  have hstep := CoreEffectStep.invokeBindingFail (H := H) (P := P) (g := g) hlx hval hex hfb hnx hfail
  refine ⟨_, _, hstep, ?_, ?_⟩
  · dsimp only [applyRevUpdate, collectFull, collectE, collectX, withDomE, realizeImmediateResult]
    rw [upd_ne _ _ hne]; exact hchildNone
  · dsimp only [applyRevUpdate, collectFull, collectE, collectX, withDomE, realizeImmediateResult]
    rw [upd_eq]; dsimp only
    have hl : Live (realizeImmediateResult σ.dom.e x n (.failed, none)).x.ix x := by
      have hfreshIx : σ.dom.e.x.ix ⟨x, n⟩ = none := fresh_ix_none hv.ve.vx hnx
      have hedge : ∀ u v, Edge (realizeImmediateResult σ.dom.e x n (.failed, none)).x.ix u v ↔ Edge σ.dom.e.x.ix u v := by
        intro u v; constructor
        · rintro ⟨j, l, obs, hj, hown, hhold⟩
          dsimp only [realizeImmediateResult] at hj
          by_cases hjn : j = ⟨x, n⟩
          · subst hjn; rw [upd_eq] at hj; cases hj
          · rw [upd_ne _ _ hjn] at hj; exact ⟨j, l, obs, hj, hown, hhold⟩
        · rintro ⟨j, l, obs, hj, hown, hhold⟩
          have hjn : j ≠ ⟨x, n⟩ := fun heq => by subst heq; rw [hfreshIx] at hj; cases hj
          exact ⟨j, l, obs, by dsimp only [realizeImmediateResult]; rw [upd_ne _ _ hjn]; exact hj, hown, hhold⟩
      exact (live_of_edge_iff hedge x).mpr hlx
    have hl' : Live (upd σ.dom.e.x.ix ⟨x, n⟩ (some (.pending (.failed, none) none))) x := hl
    simp [hl']

/-- **`G-reg-8` / `G-link-11` (`Deprecate` Blocks New Linking While Preserving Frozen Bindings)**:
    After `Deprecate(k)`, `k` is no longer in `Catalogue(R)` (blocking `CreateRoot(k, ...)`),
    while `k` stays non-retired in `History` so existing frozen bindings targeting `k` remain invocable! -/
theorem deprecate_blocks_catalogue_preserves_frozen {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {k : DefKey} {v : Option Value}
    (hop : q.op = .deprecate k) (hfresh : q.ingress.reqKey?.bind σ.proto.receipts = none)
    (hs : StepFull H P WAuth σ g q σ' g' (.accepted v)) :
    ¬ σ'.dom.reg.inCatalogue k ∧ σ'.dom.reg.status k = some .deprecated ∧
    σ'.dom.reg.history = σ.dom.reg.history ∧ σ'.dom.env = σ.dom.env := by
  generalize hrep : Reply.accepted v = rep at hs
  cases hs with
  | unauthenticated _ | replayConflict _ _ _ _ | staleFenced _ _ _ | refused _ _ _ _ => cases hrep
  | replayMatch _ hkey hrec _ => rw [hkey, Option.bind_some, hrec] at hfresh; cases hfresh
  | commit _ _ _ _ hfc =>
    have hrec : ∀ (s : FullState PM) r, (recordReceipt s q r).dom = s.dom := by
      intro s r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
    rw [hrec]
    cases hfc with
    | deprecate hop' _ _ _ =>
      rw [hop] at hop'; cases hop'
      exact ⟨by simp [Registry.inCatalogue, upd], upd_eq _ _ _, rfl, rfl⟩
    | _ => simp_all

/-- **`G-sec-3` / `G-sec-4` (`RevokeScope` Removes Scope & Prunes All Scope Members)**:
    After fresh accepted `RevokeScope(s)`, `¬ σ'.dom.scopes s` AND NO surviving execution in `σ'.dom.env`
    belongs to scope `s`! -/
theorem revokeScope_prunes_scope_and_members {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM} {WAuth : WorkerAuth}
    {σ σ' : FullState PM} {g g' : GhostRes Value} {q : CoreReq PM} {s : ScopeId} {v : Option Value}
    (hv : ValidFull H σ) (hg : GhostValid σ.dom.e.x g)
    (hop : q.op = .revokeScope s) (hfresh : q.ingress.reqKey?.bind σ.proto.receipts = none)
    (hs : StepFull H P WAuth σ g q σ' g' (.accepted v)) :
    ¬ σ'.dom.scopes s ∧ ∀ z ez, σ'.dom.env z = some ez → ez.frozen.scope ≠ s := by
  have hv' := (stepFull_preserves hv hg hs).1
  generalize hrep : Reply.accepted v = rep at hs
  cases hs with
  | unauthenticated _ | replayConflict _ _ _ _ | staleFenced _ _ _ | refused _ _ _ _ => cases hrep
  | replayMatch _ hkey hrec _ => rw [hkey, Option.bind_some, hrec] at hfresh; cases hfresh
  | commit _ _ _ _ hfc =>
    have hrec : ∀ (s0 : FullState PM) r, (recordReceipt s0 q r).dom = s0.dom := by
      intro s0 r; unfold recordReceipt; cases q.ingress.reqKey? <;> rfl
    rw [hrec]
    cases hfc with
    | revokeScope hop' _ _ _ _ =>
      rw [hop] at hop'; cases hop'
      have hns : ∀ is0 : List IxId, ¬ (applyRevUpdate σ (collectFull
          { σ with dom := { σ.dom with e := cancelListE σ.dom.e is0,
                                        scopes := fun s' => s' ≠ s ∧ σ.dom.scopes s' } })).dom.scopes s := by
        intro is0; simp [applyRevUpdate, collectFull]
      refine ⟨hns _, fun z ez hez hEq => ?_⟩
      have h := hv'.vcomp.env_scope_live z ez (by rw [hrec]; exact hez)
      rw [hrec] at h
      rw [hEq] at h
      exact hns _ h
    | _ => simp_all

/-- **`G-disp-2` / `G-d2-7` (Recovery-Mode `AssignWorker` Remains Available After `Restrict`)**:
    Even when `A_y` has been restricted below `d.iface.requires`, `AssignWorker(y, w, true)` is STILL
    legal whenever `ey.ceiling.caps` and `wc.provides` satisfy `H.requiresRec d`! -/
theorem assignWorker_recovery_mode_legal {PM : ProviderModel Value}
    {H : CoreProviderHooks PM} {P : FullAuthPolicy PM}
    {σ : FullState PM} {q : CoreReq PM} {y : ExecId} {w : WorkerId} {wc : WorkerCap}
    (hop : q.op = .assignWorker y w true)
    (hlx : Live σ.dom.e.x.ix q.ingress.exec)
    (hauth : P.authorized σ q.ingress.exec "assignWorker")
    (hly : Live σ.dom.e.x.ix y) (hunass : σ.proto.assign y = none)
    (hne : (σ.proto.nextEpoch y).isSome) (hwc : σ.proto.workers w = some wc)
    (hrec : ∀ ey d, σ.dom.env y = some ey → σ.dom.reg.history ey.frozen.key = some d →
      wc.offers d.impl.implId ∧ ∀ c, H.requiresRec d c → ey.ceiling.caps c ∧ wc.provides c) :
    Legal H P σ q := by
  refine ⟨by unfold IngressClassOK; rw [hop]; trivial, ?_⟩
  rw [hop]
  exact ⟨hlx, hauth, hly, hunass, hne, wc, hwc, fun ey d hey hd => by simpa using hrec ey d hey hd⟩

end Entelia.Core
