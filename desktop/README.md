# entelia Desktop

An app that installs and runs entelia on this machine, and watches it.

- **Docker mode**: the Compose stack (`deploy/compose`: API, workers, console, PostgreSQL,
  SeaweedFS), started and stopped from the window; each service's state, health, ports and logs;
  the image built from the entelia source (development) or pulled from its registry (installed).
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
npm run dist                    # dist/entelia Desktop-<version>.AppImage
```

`electron . --smoke out.png` opens the window hidden, renders the dashboard once against the
real state, saves it and quits.
