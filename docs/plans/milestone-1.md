# Milestone 1 — Entelia execution infrastructure

**Status:** draft for review. **Goal:** a reliable, durable execution infrastructure on which
arbitrary programs, written with the SDK, run on Workers connected to an unchanged Engine, with the
semantics of `entelia-formal` `v0.1.0` (`9d3b2d1`). Scope and exclusions:
[`../overview.md`](../overview.md) §6. Design: [`../architecture.md`](../architecture.md).

## Acceptance criteria

1. Any program can be written with the SDK, at Level 1 or Level 2, without changing the Engine.
2. Independent Worker processes connect to the Engine through the standard API.
3. Only executable executors are offered, and while Workers ask for work, every executor that stays
   executable is eventually offered (E12 selection and opportunity fairness); no busy loop on
   exposed executors.
4. Several Workers execute different executors concurrently; a legal commit is never rejected
   because others committed since its observation (D-T at the DEM).
5. Every commit is atomic and applied at most once (D-3); a Worker can learn the outcome of a
   commit whose response it lost (`applied`, `rolled_back`, `not_applied`).
6. After a Worker fails or loses its lease, another Worker continues from the committed state.
7. After the Engine process is killed, every acknowledged commit is present and nothing partial is.
8. Restore replays a journal prefix, increments the generation, ends every right and never reuses
   an allocation name.
9. Conformance is checked: the formal concrete runs replay exactly; random histories agree with the
   independent oracle on logical state after every transition.
10. **Product independence:** `entelia-engine` depends on no database, network, async runtime or
    framework crate (checked in CI), and the SQLite store passes the reusable store conformance
    suite.
11. A developer can install, start a server, and run the reference Workers from the documentation.

## Phases

Each phase ends with a review gate. After Phase 0, work goes through short-lived branches into
`develop`.

### Phase 0 — Reset and archive

**Nothing here runs before the maintainer approves the procedure; each remote step (R) is
confirmed again before it runs.** Facts found on 2026-12-07: the local clone has 13 branches (3 on
the remote), one stash, staged deletions, modified and untracked files; the remote has `main`,
`develop`, `0.0.2-dev`, tag `v0.0.1` with a GitHub Release, two merged pull requests, and three GHCR
packages linked to the repository (`entelia`, `entelia-engine`, `charts/entelia`); `entelia-app`
references the repository and its images.

1. **Working tree.** Archive the working tree as files, separately from git: a tarball of the clone
   including untracked files (excluding `.venv`, `target`, caches), with a file listing and
   checksums, in `~/backups/`. Then commit the same state (staged, unstaged, untracked) on a local
   branch `archive/worktree-2026-12-07`.
2. **Git refs.** `git bundle create ~/backups/entelia-full-2026-12-07.bundle --all` plus the stash
   (`refs/stash` and its reflog entries as branches `archive/stash-N`); record
   `git for-each-ref` and `git stash list` next to it.
3. **Restore test.** Clone from the bundle into a scratch directory; compare every ref with the
   original; extract the tarball and compare with the working tree.
4. **Remote inventory.** Record the Release and its assets (download them to `~/backups/`), issues,
   pull requests, Actions workflows and secrets names, branch protection, the three packages and
   how each is linked, and every reference from sibling projects (`entelia-app`,
   `entelia-agents`, and any other found by searching the workspace). Check — not assume — what a rename does to the packages and the Actions
   references (GitHub documentation, then the actual state after step 5).
5. **(R) Rename** `adventibus/entelia` → `adventibus/entelia-archive`. Verify issues, pull
   requests, the Release, Actions history and package links.
6. **(R) Complete the archive.** Push the local-only branches, `archive/*` branches and the stash
   branches; compare `git ls-remote` with the local refs.
7. **(R) New repository** `adventibus/entelia`, empty. Creating it removes GitHub's redirect from
   the old name, so every link to old content must use `entelia-archive`.
8. **New root commit** on `develop` with only the reviewed documents; `develop` the default
   branch; `main` created at the first release (workspace rules).

Afterwards: move the old clone to `workspace/entelia/entelia-archive`; clone the new repository at
`workspace/entelia/entelia`. `entelia-app` and `entelia-agents` keep referring to a specific
commit or tag of `entelia-archive` until the new Engine replaces it; a note in their READMEs. No
package, image, tag or release is deleted.

**Gate:** the restore test passes; archive refs equal local refs; the inventory is recorded; the
new repository has one root commit.

### Phase 1 — Project definition

- **Deliverable:** [`../overview.md`](../overview.md).
- **Gate:** the maintainer approves the document.

### Phase 2 — Architecture

- **Deliverable:** [`../architecture.md`](../architecture.md).
- **Gate:** the maintainer approves the document (approved in principle on 2026-12-07).

### Phase 3 — Implementation specifications

- **Deliverables:** [`../spec/engine.md`](../spec/engine.md) (transactions per transition,
  legality, realization, Executable, restore, logical snapshot, Clock and Notifier);
  [`../spec/store.md`](../spec/store.md) (Store contract, conformance suite, SQLite schema);
  [`../spec/api.md`](../spec/api.md) and [`../../api/openapi.yaml`](../../api/openapi.yaml)
  (revised from the drafts); `spec/worker.md` (Worker loop, leases, outcome queries, SDK levels);
  `tests/vectors/` (encoding vectors; formal concrete runs transcribed as data).
- **Gate:** an independent review against the formal baseline finds no blocking issue; every
  operation, table and algorithm names its formal source or its `architecture.md` decision; formal
  requirements, implementation choices and product bindings are kept apart
  ([`../specification.md`](../specification.md)).

### Phase 4 — Reference runtime

- **Tasks:** Cargo workspace and CI (including the dependency check of criterion 10);
  `entelia-engine` (types, legality, realization, transitions, Executable, journal, identities,
  restore without checkpoints, the contracts); `entelia-store-sqlite` (in-memory and file);
  the store conformance suite; `entelia-test-oracle`.
- **Tests:** unit tests per premise and per step rule; store conformance; the formal runs
  (`Execution/Run.lean`, `Distributed/Run.lean`, `Specialized/Run.lean`, `CEM/Run.lean`) on Engine
  and oracle; property tests over random multi-Worker histories with illegal proposals and
  restores, compared on logical snapshots: ownership, `Replay(M0, J) = M`, `Rel` on held rights
  (D-4), name uniqueness (G3), message accounting (G5), Executable.
- **Acceptance:** criteria 4, 8, 9, 10 at the library level.

### Phase 5 — Durable runtime

- **Tasks:** checkpoints and restore from them; receipts; durability settings.
- **Tests:** process kills during transitions (failure injection at every write and at fsync);
  acknowledged commits survive; restore from every checkpoint position agrees with the oracle;
  throughput and latency measured and recorded.
- **Acceptance:** criteria 5 (at the library level), 7, 8.

### Phase 6 — Server

- **Tasks:** composition root; Engine API, External API with inbox and outbox, admin plane; leases
  and reaper; long-poll; offer policy; tokens; `init`, `serve`.
- **Tests:** every response conforms to the OpenAPI document; each response is a legal transition
  per the oracle; zombie commit after lease expiry; lost commit response and outcome query; restore
  during activations; restart with held rights; no busy loop on exposed executors.
- **Acceptance:** criteria 2, 3, 5, 6 over HTTP.

### Phase 7 — Python SDK

- **Tasks:** `wire`, `codec` (`cbor2` with the data-model checks and the vectors), `client`,
  `execution` (Level 1), `program` (Level 2, Core C9 translation), `worker` (K3 loop, leases,
  capacity, outcome queries).
- **Tests:** SDK-built executions checked locally and by the Engine; encoding vectors; C9 clauses
  checked structurally on sample programs; formal runs reproduced by Python Workers over HTTP.
- **Acceptance:** criterion 1.

### Phase 8 — Reference Workers and system tests

- **Tasks:** the reference Workers (`architecture.md` §2.6); system tests with several Worker
  processes, killed Workers, a killed server, restores.
- **Acceptance:** criteria 1–8 end to end.

### Phase 9 — Verification and release gate

- Full suites green locally and in CI; independent review of the milestone against the formal
  baseline; developer documentation (criterion 11); a dev build tried by hand.
- Report to the maintainer. Version number, creation of `main` and tags only on an explicit request
  (workspace rules).

## Milestone 2 (outline)

Entelia-Core programs on the SDK: Core protocol, the bootstrap `{u, Root}` as an `M0`, User
(C11.1), Generic Registry with Root as its initial instance (C5.1), Generic Provider (C4.1),
environments E0–E3 (C6.1); `Core/AdminRun.lean` and Runs A–E reproduced end to end. Planned in
detail after Milestone 1.
