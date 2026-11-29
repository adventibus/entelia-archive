# entelia Desktop

> **Paused.** This app drives the Python engine and console of 0.0.2, which 0.0.3 removed. It is
> not built, tested or released until it runs `entelia-engine` (and `entelia runtime`) instead.

An app that installs and runs entelia on this machine, and watches it: Linux, macOS and Windows
(the installers are on each GitHub release; the builds are not signed yet).

- **Docker mode**: the Compose stack (`deploy/compose`: API, workers, console, PostgreSQL,
  SeaweedFS), started and stopped from the window; each service's state, health, ports and logs;
  the image `ghcr.io/kimgreg/entelia:<app version>`, pulled (installed app) or built from the
  entelia source (development).
- **Local mode**: no Docker. **Install** makes a private Python environment in the app's folder
  with entelia and its console from the entelia GitHub release; **Start** runs a server and the
  console from it on SQLite and a local folder.
- **Open console**: the console in its own window, signed in with the app's token.

The token is made on first start and kept in the app's settings file (readable by this user
only); the window never sees it. The default application is the bundled survey sample; point
**App folder** and **Configuration** at your own agents.

```bash
npm install
npm start                       # the app
npm test                        # core tests; the Docker stack and a release install when available
npm run dist                    # this platform's installer in dist/
```

`electron . --smoke out.png` opens the window hidden, renders the dashboard once against the
real state, saves it and quits.
