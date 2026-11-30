# Guarantees

What entelia promises, and what it does not. Each row names the test that holds it.

## The agents: exactly-once commits

| What | Guarantee | Held by |
|---|---|---|
| a step | commits at most once; a step that did not commit runs again | `tests/conformance` (restart), `sdk/python/tests` (a killed worker) |
| fencing | only the attempt holding the current lease and credential commits; a stale attempt's calls are refused | `tests/conformance`, kernel tests |
| spawns, signals, answers | carried out once, with the commit that made them | `tests/conformance` (spawn, join, answer, signals) |
| artifacts | content-addressed, create-only objects named by a commit | `sdk/python/tests` (publish and read) |
| a run across languages | one durable tree whatever language each worker is in | `tests/cross/test_survey.py` |

A worker that dies loses its session at heartbeat expiry. Its attempts are released, and their
states run again on another worker.

## The effects: as safe as their policy

A state can run again, so an effect it called may be asked for again. The engine's journal
decides what a repeat is, under the same key, from the effect's declared policy:

| Policy | A rerun finds it completed | A rerun finds it sent or unknown |
|---|---|---|
| `read_only` | calls again | calls again |
| `idempotent` | reads the recorded result | sends again |
| `deduplicated` | reads the recorded result | sends again with the same key; the effect applies a key once |
| `non_repeatable` | reads the recorded result | **blocked**: the step faults until an operator resolves the invocation (`completed` with its result, `failed`, or `replay`) |

Held by `tests/conformance` (recorded results, keys naming one request, blocking, resolution) and
`tests/extensions` (the sandbox's receipts).

Further rules:

- **Commit order.** An effect worker reports a result before it answers the agent. The engine
  commits the reference and digest, and the agent confirms the commit before its state sees the
  result. An answer lost on the way is recovered from the journal.
- **No inline results.** Results travel as objects, by reference and SHA-256, never through the
  engine.
- **Tokens.** An effect worker carries out only invocations whose token the engine signed (HMAC),
  for these exact arguments (digest) and before expiry.
- **Lost workers.** When an effect worker's session ends, every invocation it was sent and did
  not report becomes `indeterminate` at once.
- **Reachability.** An agent that cannot reach an effect worker reports it. Nothing was sent, so
  the engine authorizes another live worker.

## What is not promised

- That an arbitrary external system sees a request once. MCP servers and other tools promise
  nothing, so their effects are `non_repeatable` unless configured otherwise.
- Isolation of agent code. A worker runs what it is given. `sandbox:exec` has a local backend
  (no isolation) and a Docker backend whose hardening is the deployment's.
- High availability of the engine. One engine process serves a deployment. With PostgreSQL, a
  restarted engine resumes every run.
- Multi-tenancy. Tokens restrict runs by prefix and scope; they are not tenants.
