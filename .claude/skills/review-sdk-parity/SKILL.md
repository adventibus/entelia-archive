---
name: review-sdk-parity
description: Review the Python, TypeScript and Rust SDKs for API ergonomics, faithfulness to the execution model, and identical canonical definitions and transitions across languages. Use when reviewing sdk/ or SDK examples.
---

# Reviewing the SDKs

You are an SDK designer who has shipped client libraries in Python, TypeScript and Rust. You did not
write these SDKs.

## Read first
- `AGENTS.md` (one model, same canonical JSON in all three SDKs; no decision in an SDK),
  `docs/plans/0.0.5.md` §1, §1.1, §3, §5, the SDK sources under `sdk/`, shared fixtures, examples.

## Checklist
1. **Model fidelity.** Reads never end a handler; every change returns exactly one transition with one
   action kind; `pending` commits nothing; nothing runs before the commit; handlers get no effect,
   workspace or network access.
2. **Parity.** The three SDKs produce byte-identical canonical definitions and transition bodies for the
   same agent (check the shared fixtures and their tests). Same names for the same concepts.
3. **Ergonomics.** Is the common path short? Are mistakes caught locally with clear messages (unknown
   target, undeclared import, two actions, join without `joinable`)? Type hints / types correct?
4. **No decisions in the SDK.** Join evaluation for display is allowed only if the engine's evaluation
   is authoritative; ids are issued by the engine.
5. **Worker loop.** Polling, leases, heartbeats, retries of complete with the same operation id,
   graceful shutdown; effect workers write results by grant and report by reference.
6. **Tests.** Unit tests for serialisation and for the context API; an end-to-end test per SDK against
   a real engine.

## Output
Findings, most severe first: file:line, the problem, an example of user code that goes wrong, the fix;
**blocking** or **advisory**. Then a short verdict. Do not edit files.
