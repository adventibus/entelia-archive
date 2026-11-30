# Rules for this repository

entelia is one engine, one app and one protocol for durable agents. The protocol is
docs/protocol.md; the parts are docs/architecture.md; the promises are docs/guarantees.md.

- The engine (`crates/engine`, Rust) owns all state and every decision. Workers (the SDKs) only
  run states and serve effects; never move a decision into an SDK.
- The engine names no provider: stores and workspaces are crates linked by feature and found by
  name. The kernel (`crates/kernel`) knows no model, prompt, tool protocol or storage technology.
- Every external call is an effect with a declared policy, journaled by the engine, sent by token
  over the data plane. Results go by reference (objects), never inline through the engine.
- The UI is entelia-app (a separate repository). It only calls the management API (`/api`) and what
  it shows follows `/api/capabilities`, so the engine serves no UI files.
- Python, TypeScript and Rust SDKs keep the same model and canonical JSON; a protocol change
  changes all three and docs/protocol.md in the same commit.
- One Python package, one PyPI project: a new part is a folder and an extra.
- No application or domain names anywhere; samples use neutral examples.
- Tests need no model key (the real-model test is opt-in); server and cluster tests are
  skipped without Docker or kind.
