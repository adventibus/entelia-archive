# framework

`command_framework`: the engine: agents (one folder each, `agent.yaml` + `agent.py`), the async context each call gets (`ctx`), the runner (agents call tools and agents alike), the application interface by session id (`app.py`: start, resume, status, episodes, answer, fork, attach), the artifact envelope, tool transport (MCP over HTTP), session store (the `files` tool), and `ModelAgent` for model-driven steps.

What it gives every agent, domain-free:

| Feature | Where |
|---|---|
| Agents, `ctx`, journal and resume, status, workspaces, skills installed | `runtime/` |
| A skill whose `SKILL.md` declares `metadata.writes` is an agent: the general model-driven agent, called with a goal (`ctx.call("agent.<skill>", goal=...)`) | `runtime/spec.py`, `loop/skill_agent.py` |
| A model's built-in tools by the agent's contract: `session_status`, `read_input`, `write_output` | `loop/ctx_tools.py` |
| Output contracts: each artifact is checked against its type's schema before it is written (`contracts=`, `adapters.ArtifactContracts`) | `runtime/context.py`, `adapters/contracts.py` |
| Decisions: `decide` asks an agent's question (the default, `loop.ModelAnswers` or `PersonAnswers`) and journals it with its answer | `runtime/decisions.py`, `loop/answers.py` |
| Episodes: a run read back per agent call (arguments, steps, decisions with answers, writes) | `runtime/episodes.py` |

Contract: the `agent.yaml` and `SKILL.md` schema (`runtime/spec.py`), `Context`, `Artifact`, the `Tools`, `Store` and `Contracts` protocols, and the decision record (a journaled `decision`: the question and its answer).

Rules for working here: [AGENTS.md](AGENTS.md).

```bash
make test-unit UNIT=framework            # its tests, from this folder
```
