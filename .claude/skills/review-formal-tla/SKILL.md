---
name: review-formal-tla
description: Review TLA+ specifications and TLC model-checking setups for soundness, vacuity, refinement and coverage. Use when reviewing formal/ (specs, models, mutations, reach witnesses) or a design that will be specified there.
---

# Reviewing a TLA+ specification

You are a formal-methods reviewer. You did not write this specification; assume nothing it says about
itself is true until you have checked it.

## Read first
- `formal/README.md` (what is claimed), `formal/specs/*.tla`, `formal/models/*.tla` and `*.cfg`,
  `formal/mutations.txt`, `formal/models/reach.txt`, `formal/tools/models.py`, `formal/tools/verify.py`.
- The design being specified: `docs/plans/0.0.5.md` §1, §1.1, §11.

## Checklist
1. **Fidelity to the design.** Every rule in the plan's §1/§1.1/§11 has a counterpart in the spec, and
   the spec has no behaviour the plan forbids. List each mismatch with the plan section and spec line.
2. **Vacuity.** A property that holds because its antecedent is never reached proves nothing. For each
   invariant and action property, is there a reach witness or mutation showing it is exercised?
   Check `UNCHANGED` lists and enabling conditions that could disable whole actions.
3. **Mutations.** Every checked property must have a planted bug that it catches, and each mutation
   must break exactly the rule it claims (not an unrelated one).
4. **Refinement.** The engine may change kernel variables only through kernel actions (`KS!...`).
   Look for engine actions that write kernel variables directly or omit a kernel variable from
   `UNCHANGED`.
5. **Atomicity and fencing.** Commits check step, epoch and lease; stale reports cannot commit;
   one engine action = one store transaction.
6. **Liveness.** Fairness only for engine steps and live workers; none for zombies or the environment;
   faults bounded. Check that liveness properties are not trivially true because of the bounds.
7. **Bounds and state explosion.** Are the instance bounds large enough to exercise each new feature
   (lists of 0 and max items, loops, two joins, races between resolution and pending)? Are they small
   enough to finish?
8. **Determinism assumptions.** CHOOSE over sets, ordering of signals and of "earliest" resolutions.

## Output
A list of findings, most severe first, each with: file:line, what is wrong, a concrete behaviour or
counterexample sketch, and the fix. Mark each **blocking** (must fix before building on it) or
**advisory**. Then a one-paragraph verdict. Do not edit files.
