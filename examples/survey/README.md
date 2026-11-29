# Survey: one run across three languages

`survey:run` (Python) inspects each site in a child agent, alternating between
`survey:inspect-ts` (TypeScript) and `survey:inspect-rs` (Rust). Each inspector calls
`survey:measure` (served by the TypeScript worker) and `survey:record` (served by the Rust worker,
which writes into the run's workspace). The engine journals every effect and hands each step to
whichever worker serves its agent; a person approves the report.

```bash
entelia-engine serve --port 8080 --data-dir .entelia &
node examples/survey/ts/inspect.ts --url http://127.0.0.1:8080 &
cargo run -p survey-inspect -- --url http://127.0.0.1:8080 &
python examples/survey/python/survey.py --url http://127.0.0.1:8080 &
entelia run survey:run --input '{"sites": ["north", "harbor", "ridge"]}' --wait
entelia questions          # then: entelia answer <question_id> true
```

`tests/cross/test_survey.py` runs this, and kills the Rust worker in the middle of a state to show
the step move to a restarted worker.
