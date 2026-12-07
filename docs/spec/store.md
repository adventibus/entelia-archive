# Store contract and SQLite store

**Status:** outline; written in Phase 3 after [`../architecture.md`](../architecture.md) is
approved. Architecture: §2.2 (contract, conformance suite, SQLite choice), §3.12 (physical
metadata).

This document will fix:

1. **The contract** (Rust trait in `entelia-engine`): the transaction operation and its
   guarantees (atomic, serializable, durable on return); typed reads and writes of executors,
   endpoints, rights and meta; journal append, range read and truncation; checkpoints; receipts,
   inbox and outbox; offer queries. Values the Engine encodes are opaque bytes to the backend.
2. **Failure semantics.** What a backend returns on I/O failure, conflict or corruption, and what
   the Engine does with it (a transition either commits whole or not at all; D7).
3. **The conformance suite** (feature `store-conformance`): atomicity with an injected failure at
   every write of a transaction; serializability of concurrent transactions; durability across
   reopen; truncation and checkpoint lookup; offer ordering; receipts and inbox across restore.
4. **The SQLite schema**: tables, columns, indexes, pragmas (WAL, `synchronous=FULL`), the writer
   discipline, migrations, and what is fsynced before a transition's result is returned.
