# Stability and versions

entelia is at 0.0.x: interfaces may change between releases, and the release notes say what
changed.

- **Protocol.** Workers and the engine agree on a protocol version at hello (`"3"`, since 0.0.5).
  Protocols 1 and 2 are retired: a 0.0.3 worker is refused with a message to upgrade its SDK.
- **Management API.** `api_version` `"2"` (since 0.0.5), in `/api/capabilities`; an app checks it.
- **Store.** 0.0.5 keeps each run as one document in the store. It does not read the runs of a
  0.0.3 store: start 0.0.5 on a new data folder (or database) and let 0.0.3 runs finish first.
- **Canonical JSON.** RFC 8785 (JCS), the same bytes in the engine and every SDK; a definition's
  digest depends on it.
- **Definitions.** An agent or effect version is immutable. A changed declaration under the same
  version is refused, so give it a new version.
- **Packages.** One Python package, `entelia`, with extras for the standard extensions. Releases
  0.0.x are GitHub releases only (wheels and engine binaries), and PyPI carries the package from
  0.1.x. Images go to GHCR (`ghcr.io/kimgreg/entelia-engine`, `ghcr.io/kimgreg/entelia`), and the
  Helm chart to `oci://ghcr.io/kimgreg/charts/entelia`.
