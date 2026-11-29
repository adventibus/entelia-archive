# Stability and versions

entelia is at 0.0.x: interfaces may change between releases, and the release notes say what
changed.

- **Protocol.** Workers and the engine agree on a protocol version at hello (`"2"`). Protocol 1
  is retired (docs/protocol-v1.md is kept for reference).
- **Store format.** The store records its format (4: documents for definitions, invocations,
  grants and tokens). The engine upgrades format 3 when it opens it and refuses a newer format.
- **Definitions.** An agent or effect version is immutable. A changed declaration under the same
  version is refused, so give it a new version.
- **Packages.** One Python package, `entelia`, with extras for the standard extensions. Releases
  0.0.x are GitHub releases only (wheels and engine binaries), and PyPI carries the package from
  0.1.x. Images go to GHCR (`ghcr.io/kimgreg/entelia-engine`, `ghcr.io/kimgreg/entelia`), and the
  Helm chart to `oci://ghcr.io/kimgreg/charts/entelia`.
