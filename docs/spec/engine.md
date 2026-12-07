# Engine implementation specification

**Status:** outline; written in Phase 3 after [`../architecture.md`](../architecture.md) is
approved. The store contract and the SQLite schema are in [`store.md`](store.md). The earlier
draft of this file (an arrival index, type routing) is superseded by `architecture.md` §3.

This document will fix, with the formal source of each item:

1. **Encodings** the Engine uses for payloads, views, declared contexts and realized steps when it
   hands them to the store as opaque bytes.
2. **One transaction per transition.** For acquire (selected or named), commit, empty commit,
   release, revoke, restore: the premises checked, in which order, the rows read and written, and
   the error returned for each failed premise (D6).
3. **Local legality.** The `LExec_n` check on the right's stored view, step by step (D3).
4. **Realization.** Renaming to `(x, n, i)`; read residuals by subtraction from the actual payload
   (`architecture.md` §3.1); targets of `dup` and `xfer`; spawn identities `at(η, |J|+1, i)`;
   the updated view `Upd^ρ` (D5, D-V2).
5. **Executable.** Declared contexts, the set of executors whose context a commit changes, digest
   and exact comparison, `executable_since` for offers (E12.3, `architecture.md` §3.2–3.3).
6. **Journal and identities.** Record contents; `Cre` assignment; record indices counting empty
   records (E4, E-SP).
7. **Restore.** Checkpoint selection, replay, truncation, `η + 1`, ending rights, keeping
   `next_right`, recomputing Executable; status of receipts and inputs afterwards (E6, D6).
8. **Restart.** Behaviour on reopening with held rights and expired leases (D7).
9. **Initial configuration.** Validation of `M0` (Foundation validity, initial names only, K5).
10. **Logical snapshot.** The representation in which Engine and oracle are compared: executors,
    data, endpoints, owners, payloads, rights, `Issued`, generation, journal, Executable.
11. **Contracts the Engine defines** besides the store: Clock, Notifier.
