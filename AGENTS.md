# Rules for this repository

entelia is a durable execution runtime for composable agents. Its execution design is
docs/design.md; what surrounds the kernel is docs/architecture.md.

- Layers point one way: kernel ← sdk ← providers ← runtime ← server, client, cli, testing
  (`tests/test_layers.py`). Extensions (`entelia/<extra>/`, each behind its extra) use the core
  only; the core never imports one, so `pip install entelia` alone works. One package, one
  PyPI project: a new part is a folder and an extra, never another distribution.
- The kernel knows no model, prompt, skill, tool protocol or storage technology. Model-driven
  behaviour, MCP and the console are extensions.
- Every external call is a tool with a declared policy; never add a path that bypasses the
  effect manager.
- No application or domain names anywhere; samples use neutral examples.
- Tests use fakes and need no server or model key (the real-model sample test is opt-in).
- A change to the execution rules changes docs/design.md; a change to the parts around it
  changes docs/architecture.md, in the same commit.
