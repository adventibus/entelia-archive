# Samples

Each sample is a folder with its agents, its tools, a `entelia.yaml`, and a test in
`tests/test_samples.py`. Run them from the repository root.

| Sample | Shows |
|---|---|
| [orders](orders) | native state machines; Python tools with policies; a person approves a backorder; a payment whose response is lost is retried with its idempotency key and charged once; a child's fault is decided by a person |
| [research](research) | children in parallel; two tool calls at once inside a state; a CPU-heavy ranking in a process; slots |
| [assistant](assistant) | an agentic agent pricing a quote with MCP tools (stdio) under a pinned skill, approved by a decider; a scripted model, or a real one with `ENTELIA_REAL_MODEL=openai/gpt-oss-20b` and an OpenRouter key |
| [recovery](recovery) | a process killed in the middle of a state resumes from the store: the committed state is not run again, the unfinished one reruns with the same key |
| [shared_coding](shared_coding) | a lead and two workers in one shared workspace, each in its own sandbox (`entelia.providers.effect.opensandbox`, fake backend by default): asynchronous spawn, selective join, folder ownership, repeat-safe edits, shell commands as durable effects; a lost submit answer leaves a worker for an operator, and the lead waits for it |
| [survey](survey) | one job in every deployment mode on real adapters (`tests/test_modes.py`): executors in the local process or in servers, workspaces in a local folder or on S3 (`entelia.providers.workspace.s3`), SQLite or PostgreSQL; a child kills its process mid-state and the next process, a restarted server or a second server takes the job over; a person answers through the console, which shows the tree, the files and the events |
| [application](application) | an application given to the runtime by the configuration (`application:`): its artifact envelope, its state and its agents, the same in `entelia run`, `entelia serve` and the console |
| [notes_plugin](notes_plugin) | a package unrelated to entelia, installed and enabled by name (`entelia.plugins` entry point): an agent, a Python tool, an MCP server, a skill |

```bash
entelia run order --config examples/orders/entelia.yaml \
  --input '{"order_id": "o1", "item": "lamp", "qty": 2, "amount": 30, "address": "1 Main St"}'
entelia run research --config examples/research/entelia.yaml \
  --input '{"topics": ["robots", "batteries"]}'
entelia run quote --config examples/assistant/entelia.yaml \
  --input '{"items": [{"qty": 2, "price": 3.5}, {"qty": 1, "price": 10}]}'
entelia run survey --config examples/survey/entelia.yaml --root s1 \
  --input '{"sites": ["north", "harbor", "ridge"]}'
pip install -e examples/notes_plugin
entelia run notes:digest --config examples/notes_plugin/entelia.yaml \
  --input '{"notes": ["buy milk", "call Ann"]}'
python -m pytest -q examples
```
