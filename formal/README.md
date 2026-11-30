# Formal verification of the execution model

TLA+ models of the protocol-3 execution machine described in
[`docs/plans/execution-model.md`](../docs/plans/execution-model.md), checked with TLC. The report,
[`report/report.pdf`](report/report.pdf), explains the execution model with diagrams and gives the
results, the findings that need a decision, and the limits. The TLC output behind every number is
in [`results/`](results/).

These are bounded checks of a hand-written model of the planned design, not proofs and not a check
of today's code.

## Layout

| Path | What it is |
|---|---|
| `specs/Graph.tla` | graph syntax (states, readiness, transitions, actions), the compiler's checks, the instance graphs |
| `specs/Execution.tla` | the machine: kernel commits, scheduler, agent and effect workers, signals, failures; every safety property; the refinement mapping |
| `specs/Refinement.tla` | the abstract kernel (`reduce()`) the machine must implement |
| `specs/Recovery.tla` | fairness assumptions and liveness properties |
| `specs/Composition.tla` | subgraph flattening checked against a nested call stack |
| `specs/*.matrix` | the TLC runs and the properties each checks |
| `specs/*.mutations` | planted bugs and the property that must catch each |
| `results/` | the runners' output; `numbers.tex` is generated from it by `numbers.py` |
| `report/report.tex` | the report source |

## Run

The checks use the `agent-formal-verify` plugin's runners (TLC from the TLA+ v1.7.4 release,
verified by SHA-256, kept at `~/.cache/tla/tla2tools-v1.7.4.jar`). The Makefile finds the plugin
under `~/.claude/plugins`; set `SKILL_DIR` to its `formal-verify` skill directory otherwise.

```sh
cd formal
export TMPDIR=<a directory on a disk with a few GB free>   # run B writes about 1 GB of TLC state
make check       # safety, liveness and composition; output in results/
make mutations   # every planted bug must be caught; output in results/
make report      # report/report.pdf, with the numbers taken from results/
```

`make all` does all three. Each matrix prints one `PASS` line per run and a `SUMMARY`; each
mutation file prints one `DETECTED` line per planted bug and a `SUMMARY`. `make report` needs only
LaTeX (`latexmk`, `pdflatex`) and the files already in `results/`.
