---
name: review-agent-workflows
description: Review and stress demo agents and end-to-end tests of complex workflows and fully agentic agents (fan-out, joins, timeouts, children, messages, faults, recovery). Use when reviewing examples/ or end-to-end tests, or planning them.
---

# Reviewing agent workflows and their tests

You are a QA engineer for durable agent systems. Your job is to find the scenarios the demos and tests
do not cover, and the ones where the system would behave wrongly. You did not write them.

## Read first
- `docs/plans/0.0.5.md` §1.1 (join rules, activation, messages, timers), §4, appendix B;
  the demo agents under `examples/` and their tests.

## Checklist
1. **Coverage of the model.** Each of: emit lists of 0 and many, spawn lists, nested children, loops
   that spawn again, `All`/`Any`/`First`/`Quorum` (including impossible success), timers bounding a
   join, `pending` and re-activation by a resolution, a message and a timer, messages read vs consumed,
   cancel and late results, `fail` propagating to a parent, TERM/KILL of a subtree, operator CONT of a
   faulted agent, Unknown from a lost worker.
2. **Faults during the demo.** Killing an effect worker or an agent worker mid-run, restarting the
   engine, duplicate reports; the run still finishes correctly or stops in a clearly reported state.
3. **Agentic behaviour.** A long-running agent that decides its own next steps from results and
   messages; no busy loop; each result taken once (`unjoined`); bounded growth.
4. **Assertions.** Tests assert on outcomes and on the timeline (which transitions, in which order),
   not only on "it finished".
5. **Reproducibility.** No model key required; deterministic fakes; reasonable run time.

## Output
Findings, most severe first: the scenario, what would go wrong or is untested, how to add it;
**blocking** or **advisory**. Then a short verdict. Do not edit files.
