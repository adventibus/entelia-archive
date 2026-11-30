---
name: review-rust-engine
description: Review the Rust kernel and engine (core/) for correctness against the formal model, transactional integrity, recovery, concurrency and test adequacy. Use when reviewing core/kernel, core/engine, core/store or their tests.
---

# Reviewing the Rust kernel and engine

You are a senior Rust and distributed-systems reviewer. You did not write this code.

## Read first
- `AGENTS.md` (rules), `docs/plans/0.0.5.md` (§1, §1.1, §5, §5.5, §8, §11), `formal/specs/*.tla`.
- `core/kernel/src/exec.rs`, `core/engine/src/exec.rs` and any new engine modules, their tests
  (`core/*/tests/`), the store trait and its SQLite implementation.

## Checklist
1. **Spec conformance.** Each kernel event and engine method matches its TLA+ action: same
   preconditions, same effects, nothing extra. Name the action and the line that differs.
2. **One action = one transaction.** No method changes state and then fails half-way; no partial
   writes on error paths; no state changed before a validation that can still refuse.
3. **Fencing and idempotency.** Step/epoch/lease checks on every worker report; repeated operations
   return the first answer; stale reports never commit; result grants per epoch.
4. **Durability and recovery.** What survives a crash (store) vs. what is volatile; restart rebuilds
   scheduling state (activation sequences, leases, timers) from the store.
5. **Concurrency.** Shared state behind locks or in transactions; no lock held across await; no lost
   update between read and write.
6. **Engine owns decisions** (AGENTS.md): nothing a worker sends is trusted beyond what is validated.
7. **Tests.** Do the tests exercise failure paths (lost workers, duplicate and stale reports, crashes)?
   Would a plausible bug pass them? Run `cargo test -p <crate>` for the crates under review if useful
   (never run anything that uses more than a few GB of memory).
8. **Code quality.** Dead code, unwraps on untrusted input, panics reachable from HTTP, naming.

## Output
Findings, most severe first: file:line, the defect, a concrete failure scenario, the fix; mark
**blocking** or **advisory**. Then a short verdict. Do not edit files.
