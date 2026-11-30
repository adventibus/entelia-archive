# The app

The engine serves no UI. The UI is **entelia-app** ([github.com/kimGreg/entelia-app](https://github.com/kimGreg/entelia-app)),
one app in two packagings:

- **Desktop**: an application for your machine. It starts the engine and your workers as one
  process group, restarts them when they exit, shows their logs, and stops them all when it quits.
  It reads the same `runtime.yaml` as `entelia runtime`.
- **Server**: a container image (`ghcr.io/kimgreg/entelia-app`) that serves the UI and proxies
  `/api` to the engine. The Helm chart runs it with `app.enabled=true`; Compose with
  `--profile app`.

The app only calls the management API (`/api`, see [openapi.json](openapi.json)) and follows
`/api/capabilities`: process management appears only where something manages processes (the
desktop app, or an attached Runtime Manager). `GET /` on the engine answers where the API is.
