# Guarantees

What entelia promises, and what it does not. Each row names the property of the specification
(`formal/specs/Properties.tla`, checked by TLC: `formal/README.md`) and the tests that hold the
implementation to it.

## The agents: one commit per step

| What | Guarantee | Specification | Held by |
|---|---|---|---|
| a transition | commits at most once, with its context, its target and its one action; a step that did not commit runs again on the same snapshot | `LeaseFencing`, `ReceiptConsistency`, `SnapshotStability` | `core/engine/tests/exec_conformance.rs`, `core/bin/tests/service.rs`, `sdk/python/tests` (a killed worker) |
| the declaration | a transition outside its state's declaration (target, one action, imports, maxima), a join whose condition does not hold, or a selection of another agent's promises is refused and faults the agent | `RejectInvalid`, `ConsumeOnlySeen` | `service.rs` (invalid then CONT), mutations in `formal/mutations.txt` |
| launching | effects, children and timers start only after the commit that created their promises, with the committed arguments on every attempt | `CommitBeforeLaunch`, `ArgumentStability` | `exec_conformance.rs` |
| activation | an agent runs again after every event (entry, a resolution, a message) and never again for an old one | `NoLostWake`, `NoSpuriousRun`, `HandledMonotonic` | `exec_conformance.rs`, `service.rs` (timers, messages) |
| joins | a join takes only promises it did not take before, by the rule of its condition, evaluated on the snapshot | `JoinRule`, `NoDuplicateJoin`, `JoinSound` | `core/kernel/tests/exec_conformance.rs`, `sdk/python/tests` (context) |
| children | a child's result is its end: `ok`, `fail`, or `cancelled` after TERM or KILL; one child per spawn promise | `ChildResult`, `ChildPerSpawn` | kernel conformance, `service.rs` (children and failures) |
| ending | `finish` and `fail` wait for every owned promise except timers, which they cancel; TERM cancels every owned promise | `TimersEndWithAgent`, `EndedOwnsNothingOpen` | kernel conformance |
| restarts | a restarted engine resumes every run: a worker that reconnects within one beat period keeps its leases; the leases of one that does not are released and their steps run again under a new epoch; overdue timers fire | `TimeoutLease`, `ExpireLease` (`formal/README.md` §9) | `service.rs` (restart, reconnect) |

## The effects: as safe as their policy

When a worker is lost while an effect runs, the engine's journal decides from the effect's declared
policy:

| Policy | Lost while running |
|---|---|
| `read_only`, `idempotent`, `deduplicated` | retried under a new epoch, with the same key and arguments |
| `non_repeatable` | **unknown**: never sent again; the provider reconciles it (`reconcile: true`) or an operator decides it |

Specification: `AtMostOnce`, `NoAutoRerun`, `UnknownTraceable`, `UnknownSemantics`, `ReconcileTruth`,
`LateResultRecorded`, checked by TLC on the models B, C1, C1f, C1n, C1o, C1t and C2. Held by
`service.rs` (a lost effect worker per policy; reconcile and its credential).

Further rules:

- **Results by reference.** A result is an object written through a grant, one per invocation
  epoch, reported with its SHA-256; the engine stores the reference, never the bytes. A report is
  accepted only with the epoch's credential and its own object; an older epoch's report is stale.
- **Repeats.** A repeated `complete`, `report` or poll gets the first answer.

## What is not promised

- That an outside system sees a request once. MCP servers and other tools promise nothing, so their
  effects are `non_repeatable` unless configured otherwise.
- Isolation of worker code. A worker runs what it is given. `sandbox:exec` has a local backend
  (no isolation) and a Docker backend whose hardening is the deployment's.
- High availability of the engine. One engine process serves a deployment. With PostgreSQL, a
  restarted engine resumes every run.
- Multi-tenancy. A token guards the API; it is not a tenant.
