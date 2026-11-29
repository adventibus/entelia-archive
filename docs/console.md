# Console

The engine serves the console at `/`: a static page that only calls the management API (`/api`).
It shows what the engine's capabilities allow:

| Page | What |
|---|---|
| Overview | metrics, capabilities, maintenance (pause new work) |
| Runs | start a run; a run's tree with signals (stop, continue, terminate, message), invocations, artifacts, history, workspace files |
| Questions | open questions, answered by schema |
| Invocations | unknown invocations to settle (it ran, it did not, send again) |
| Registry | agents and effects by version, with live workers and requirements; lifecycle (activate, deprecate, disable) |
| Workers | live sessions, what they serve, their data plane; disconnect |
| Workspaces | files of each workspace |
| Processes | with a Runtime Manager attached: engine and worker processes, start, stop, restart, logs |
| Settings | the API token (kept in the browser); tokens (admin) |

`tests/console/test_console.py` drives it in a browser against a standalone deployment.
