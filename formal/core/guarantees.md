# Entelia 0.0.2 guarantees catalogue

Sources: WP = docs/plans/0.0.2-whitepaper.md (line numbers), SEM = formal/core/semantics.md (line numbers). "(liveness)" = progress promise; "(assumption)" = boundary on the external world or on program/host behaviour.

| ID | Area | Guarantee | Quantifies over | Source |
|---|---|---|---|---|
| G-exec-1 | execution | Every Core step projects (via pi_Exec) to a step of the verified execution model (no Core behaviour outside the 23 rules). | every Core step, every reachable Core state | WP 106,1368; SEM 140-142 |
| G-exec-2 | execution | Valid_Exec holds in every reachable Core state (global validity, system safety). | every reachable state | WP 74,112 |
| G-exec-3 | execution | Ref conservation: every effect creates exactly one EffectRef/EventRef pair; every EventRef is held by exactly one holder and settled at most once (linear). | all EffectRefs, EventRefs in all reachable states | WP 68,74,501 |
| G-exec-4 | execution | SendRefs are copyable but only attenuating: a derived SendRef never carries more rights than its source. | every SendRef | WP 69 |
| G-exec-5 | execution | Management operations (register, deprecate, retire, discover, worker connect/disconnect, profile save, restrict/revoke, object ops) leave pi_Exec unchanged. | every management operation | WP 104; SEM 61,139 |
| G-exec-6 | execution | Execution operations (create, invoke, request an effect, report) refine verified execution rules; create and invoke project to spawn; report projects to the named execution operation. | every execution operation | WP 106; SEM 140-141 |
| G-exec-7 | execution | Execution only occurs through Act (users' requests, agents' commits, handlers/engine handling, protocol steps, native requests/ends under current assignment); nothing else changes execution state. | every state change | SEM 8-9; WP 1376 |
| G-exec-8 | execution | Agents and natives are executions of one uniform kind: create is one rule whatever the definition kind; natives may invoke agents and effects. | every execution, create rule | WP 130,667,1363,1388 |
| G-exec-9 | execution | invoke is not a kernel primitive: it resolves a registered definition and then applies existing spawn. | every invoke | WP 157 |
| G-exec-10 | execution | Lifecycle is Active/Stopped/Ending/Ended; Ended means no logical change. | every execution | WP 70,519 |
| G-exec-11 | execution | Subtree close: KILL/native end closes the execution's existing interactions; no on_exit/on_destroy hook bypasses the kernel end rules. | every ending execution | WP 70,512,519 |
| G-exec-12 | execution | Engine steps cannot end natives; native requests and ends occur only under the current assignment and epoch. | every native execution, engine step | WP 1377; SEM 9,16 |
| G-exec-13 | execution | A returned/future request id equals the id the request will have (from next and creation order) and carries no rights before the commit. | every request id stored in data | WP 601 |
| G-exec-14 | execution | Definitions and bindings are not refs: registering a definition creates no interaction; a ref exists only once a request commits. | definitions, bindings, refs | WP 180 |
| G-exec-15 | execution | Failed linking/creation leaves no partly created agent and no orphaned ref. | every failed create | WP 436; SEM 83,149 |
| G-exec-16 | execution | Operations are atomic: success is one commit, rejection changes nothing (typed rejections invalid/conflict/unknown/forbidden/in_use/stale/not_dispatchable). | every Core operation | SEM 58-59,150 |
| G-exec-17 | execution | Conditional progress holds under weak fairness (T7 kept). (liveness) | fair runs | WP 75 |
| G-exec-18 | execution | A send, grant, forward or resolve that cannot be registered leaves Ready(Failed) in P_out, consumed by a later call; it never silently disappears. | every failed such request | WP 604 |
| G-exec-19 | execution | While Ending, invoke/ask/send/control are refused; grant, resolve/forward/emit, consume, kill, withdraw, end are allowed. | every Ending execution | WP 588-599 |
| G-exec-20 | execution | kill of an already-ended target is a no-op; withdraw revokes the EventRef at its holder and resolves the interaction Cancelled. | kill, withdraw | WP 596-597 |
| G-exec-21 | execution | Core execution functions (Init) are pure and fixed with creation; initialisation needing files, connections or model calls happens as effects in the first transition. | Init of every execution | WP 510-512 |
| G-prog-1 | program/agent | Every agent step is an AgentStep of that agent's own program (Prog : Env -> Program); no agent runs another's program. | every agent step | WP 1373-1375; SEM 3,12 |
| G-prog-2 | program/agent | Each agent result is submitted as exactly ((S',D'),Req*) committed atomically (next state, next data, every request) or not at all. | every agent commit | WP 528-530,564 |
| G-prog-3 | program/agent | An invalid request refuses the whole batch commit; a refused commit is discarded and re-evaluated on the current view. | every batch | WP 603,566 |
| G-prog-4 | program/agent | Within a call nothing reaches the engine; an exception discards everything and submits nothing. | every evaluation | WP 558,563 |
| G-prog-5 | program/agent | A call that changes nothing and requests nothing is Rest and submits nothing. | state functions | WP 561 |
| G-prog-6 | program/agent | A handler's normal return, even with no change, admits the event (Q and reference space change); x.defer leaves it queued; exception submits nothing. | every handler call | WP 609-614 |
| G-prog-7 | program/agent | After a commit the evaluation is finished: no continuation, callback or resumption survives; the next evaluation is a fresh call on the new view. | every evaluation | WP 565 |
| G-prog-8 | program/agent | Requests in a batch are ordered by call order. | every batch | WP 559,602 |
| G-prog-9 | program/agent | Every result's next state is a declared edge of G_A (handlers: of R_h); state requirements are checked on every result. | every result | WP 633-634 |
| G-prog-10 | program/agent | Layers (prelude, ending function, helpers, typed data) never add an operation; they translate into the single-transaction form. | every SDK layer | WP 629,640 |
| G-prog-11 | program/agent | The view contains identity, lifecycle, (S,D), held EventRefs, EffectRefs with status, next, immutable environment; it never contains the queue. | every view | WP 576-578 |
| G-prog-12 | program/agent | Agent input/output isolation: an agent observes only its view and its outputs affect others only via requests. | every agent | WP 74,503 |
| G-prog-13 | program/agent | A transition never queries the live registry; Env_x = (ProgramVersion, Bindings, Capabilities) is part of the evaluation input. | every transition | WP 451-452 |
| G-prog-14 | program/agent | Host-side validation failures (lifecycle permissions, consume of non-ready ref, resolve/forward/emit of non-held ref, ref used twice, invalid data) are program errors, never submitted. | every host result | WP 622-623 |
| G-prog-15 | program/agent | The engine validates every result against the store; an invalid result is never committed, whatever a host returns. | every host proposal | WP 507,624 |
| G-prog-16 | program/agent | Resource safety (conservation, authority, lifecycle) holds whatever proposal a host returns. | every host proposal | WP 507,573 |
| G-prog-17 | program/agent | All SDKs submit the same value Transition(to,data,requests) for the same (view,event). | every SDK, shared vectors | WP 616-618 |
| G-prog-18 | program/agent | Reading an event is not taking it; retries are idempotent by request identity. | read, retry | WP 494 |
| G-prog-19 | program/agent | Reading the environment is pure; fetching configuration from an outside server is an effect. | environment reads | WP 295 |
| G-prog-20 | program/agent | (assumption) Transitions are deterministic and pure: result depends on the view only (no clock, randomness, I/O, unordered iteration); time and randomness are effects. | every program t,h | WP 504,571 |
| G-prog-21 | program/agent | (assumption) Hosts honour the program contract; the engine cannot check the host evaluated the declared t. Full agent refinement holds only under this assumption. | every host | WP 507-508 |
| G-prog-22 | program/agent | (assumption) Re-evaluation of a view after a crash gives the same result (purity plus program-version contract). | recovered evaluations | WP 505,572 |
| G-prog-23 | program/agent | Program code that breaks determinism cannot break resource safety (only refinement/recovery guarantees are lost). | non-deterministic programs | WP 573 |
| G-reg-1 | registry/definition | A (name,version) has at most one definition hash and one implementation hash. | every DefKey | WP 119; SEM 65,130 |
| G-reg-2 | registry/definition | register of an existing key with different hash is rejected (conflict); with the same hashes it is idempotent. | register | SEM 65 |
| G-reg-3 | registry/definition | Definition identity never changes meaning (C1): defs[k] is never overwritten with a different definition. | every key, every step | WP 1362; SEM 68 |
| G-reg-4 | registry/definition | Registration validates schema, version, imports and state graph before publishing; invalid definitions are rejected. | register | WP 190-192; SEM 65 |
| G-reg-5 | registry/definition | Definition hash covers the public interface, implementation hash covers the code; same interface with different transition code is a different program for recovery. | every definition | WP 183-184 |
| G-reg-6 | registry/definition | A changed discovery result never overwrites an existing version; a changed schema is a new version and hash. | discover | WP 244; SEM 68 |
| G-reg-7 | registry/definition | Registration requires registry.write; unauthorised registration is rejected (forbidden). | register | SEM 65 |
| G-reg-8 | registry/definition | Deprecate restricts new links only; existing executions continue unaffected. | deprecate | WP 198; SEM 66 |
| G-reg-9 | registry/definition | A definition referenced by a live execution is retained: retire is rejected (in_use) while any live env names the key. | every live env | WP 119,199-200; SEM 67 |
| G-reg-10 | registry/definition | Every env names a registered key. | every execution env | SEM 130 |
| G-reg-11 | registry/definition | Remove deletes only definitions nothing references. | remove | WP 200 |
| G-reg-12 | registry/definition | Existence, permission and availability are separate: registered does not imply a worker connected; connected worker does not imply the right to use. | definitions, workers | WP 202-204 |
| G-reg-13 | registry/definition | A worker losing its connection never removes a registered definition or an existing binding. | disconnect | WP 214; SEM 104 |
| G-reg-14 | registry/definition | Registry changes never change the meaning of existing executions (C8). | every registry operation | WP 1369; SEM 15 |
| G-reg-15 | registry/definition | New versions can be deployed while existing executions keep theirs; no two implementations under one version. | versions | WP 274-276 |
| G-reg-16 | registry/definition | Implementations needed by recovering executions are retained. | live executions | WP 276 |
| G-reg-17 | registry/definition | Agents and native effects present the same call interface to callers (C2). | every definition | WP 130,150,1363 |
| G-reg-18 | registry/definition | Definition types, schemas and hashing (numbers, optionals/null, Unicode, binary, JSON canonicalisation) are fixed so Rust, Python, TypeScript compute identical definition hashes and program inputs. | every hash computation | WP 824-825 |
| G-reg-19 | registry/definition | A configured agent is a creation specification (Definition+Config+LinkSpec), not a new execution kind. | configured agents | WP 278 |
| G-link-1 | environment/linking | Bindings(x,t) = Bindings(x,creation): bindings never change after creation (C5). | every execution, every step | WP 257,1368; SEM 131 |
| G-link-2 | environment/linking | env[x] exists iff x exists in Sigma_Exec; written once at creation, never altered afterwards. | every execution | SEM 36,131 |
| G-link-3 | environment/linking | Every live execution's bindings name registered definitions satisfying its imports and slots (type/schema compatible, published at link time). | every live binding | WP 120,1364; SEM 131 |
| G-link-4 | environment/linking | Imports are bound exactly once; slots stay within cardinality, scope and capabilities (C3). | every import/slot | WP 1378 |
| G-link-5 | environment/linking | Each link target is published, schema-compatible, and within the execution's caps. | every bound target | SEM 76-77 |
| G-link-6 | environment/linking | An existing binding is never silently moved to another tool or version. | every binding | WP 245 |
| G-link-7 | environment/linking | Binding freeze: bindings fix exact targets and versions (impl hash) at creation, reused on recovery. | every execution | WP 393,381,1403 |
| G-link-8 | environment/linking | New tools discovered or new versions published after creation do not change an existing agent's bindings; acquiring tools during execution is not a behaviour of 0.0.2. | every live agent | WP 249-259 |
| G-link-9 | environment/linking | Root agents link against the current catalogue snapshot; children link within their scope's frozen candidates and their parent's rights. | every create | WP 257-258,381 |
| G-link-10 | environment/linking | Link-spec propagation: a child inherits the scope and the narrowed capabilities of the link spec. | every child | WP 1384 |
| G-link-11 | environment/linking | Invoking through a frozen binding cannot fail linking; invoke requires binding in env[x].bindings. | every agent invoke | SEM 86-89 |
| G-link-12 | environment/linking | invoke with an invalid (non-bound) target fails as a request: the batch is refused. | agent invoke | SEM 85-86 |
| G-link-13 | environment/linking | Creation fixes together in one atomic commit: identity, parent, program version/hash, configuration, bindings, capabilities, workspace access range, initial state/data, refs (C6). | every create | WP 425-434,1367; SEM 148 |
| G-link-14 | environment/linking | A failed root creation (steps resolve/configure/link/restrict) changes nothing and is rejected. | root create | SEM 83-84 |
| G-link-15 | environment/linking | Link preview/dry run checks linking without creating anything. | preview | WP 394,891 |
| G-link-16 | environment/linking | Requirements checkable at linking are checked at linking; only temporary provider unavailability is deferred to dispatch. | workspace/provider requirements | WP 791 |
| G-link-17 | environment/linking | If the provider disappeared, executions wait or fail explicitly; they never run something with a different meaning. | executions of vanished providers | WP 246 |
| G-link-18 | environment/linking | Bindings restrict effect targets; SendRefs are rights between principals; the two authority systems are separate. | bindings, SendRefs | WP 437-438 |
| G-link-19 | environment/linking | The agent environment (bindings with descriptions and schemas) is observable to the agent. | every agent view | WP 440,451 |
| G-link-20 | environment/linking | Deployment configuration changes (adding or restarting workers) never change a running agent's program version or bindings. | every running agent | WP 370 |
| G-cfg-1 | configuration | Every execution's resolved configuration validates against its definition's schema. | every execution | WP 122; SEM 75 |
| G-cfg-2 | configuration | Resolved configuration is fixed at creation and never changes afterwards. | every execution | WP 122,303,342 |
| G-cfg-3 | configuration | Resolution order: definition defaults, then profile, then spawn overrides, then validation/authorisation; ordinary values merge by precedence. | every create | WP 338-339; SEM 75 |
| G-cfg-4 | configuration | Changing a saved profile never changes existing executions. | profile save | WP 341-342 |
| G-cfg-5 | configuration | Definition (program, graph, imports, schemas) is immutable per version. | every definition version | WP 301 |
| G-cfg-6 | configuration | Configuration, input and data are distinct: configuration fixed at creation, input becomes initial context, data changes only by transitions and handlers. | every execution | WP 301-313 |
| G-cfg-7 | configuration | Runtime metadata (lease, epoch, worker) is engine-managed, not program-writable. | every execution | WP 310 |
| G-cfg-8 | configuration | Schemas (config, input, output, effect args/results, event/observation/error payloads) share one schema system. | all payloads | WP 822-823 |
| G-cfg-9 | configuration | Resource policy limits and retry budget are an explicit contract fixed at creation. | every execution | WP 308,872 |
| G-sec-1 | authority/capabilities | Rights never override: child capabilities, workspace range, resource limits and usable effects only narrow: caps(child) is a subset of caps(parent) (C4, Valid_Capabilities). | every execution with a parent | WP 121,341,470,1365; SEM 78,132 |
| G-sec-2 | authority/capabilities | caps := request ∩ caps(creator) ∩ scope.caps at creation. | every create | SEM 78 |
| G-sec-3 | authority/capabilities | Capabilities are fixed at creation; restrict only ever narrows; revoke does not retroactively change frozen caps unless restricted. | every env.caps, restrict, revoke | WP 306; SEM 93-97 |
| G-sec-4 | authority/capabilities | restrict and revoke require management authority. | restrict, revoke | SEM 96-97 |
| G-sec-5 | authority/capabilities | Authority layers (interaction, definition, invocation, capability, management, infrastructure, data, execution credential) are not interchangeable: a SendRef to an agent grants none of the effects the agent may run. | all rights | WP 458-469 |
| G-sec-6 | authority/capabilities | An application acting for a user is limited to its delegation; an authenticated application does not get every user's refs. | application principals | WP 485-486 |
| G-sec-7 | authority/capabilities | Reading an execution's state, killing it and resolving its EventRefs are separate rights. | those operations | WP 486 |
| G-sec-8 | authority/capabilities | Agents never hold secrets in their context; agent hosts never receive provider configuration. | agent context, host input | WP 355 |
| G-sec-9 | authority/capabilities | API keys live only in the provider's secret environment; workspace credentials only in the data interface of an authorised native effect. | secrets | WP 349-352 |
| G-sec-10 | authority/capabilities | Workers' execution capabilities are distinct from agent rights (GPU worker does not give right to run GPU work). | worker caps vs agent caps | WP 696-697 |
| G-sec-11 | authority/capabilities | (assumption) A provider declaring an effect read_only is a contract by the provider: the engine enforces bindings and dispatch accordingly, actual external behaviour is not verified. | read_only effects | WP 470-472 |
| G-sec-12 | authority/capabilities | Process isolation: workers never exceed their environment's rights. | every worker | WP 1404 |
| G-sec-13 | authority/capabilities | Worker identity must be authenticated for registerWorker. | registerWorker | SEM 102 |
| G-sec-14 | authority/capabilities | External triggers enter only through an authenticated user or native execution under the existing interaction rules, never by inserting into engine queues. | trigger inputs | WP 853-855 |
| G-disp-1 | assignment/worker | Every assignment is of a committed intent to a registered worker offering the bound implementation hash (C7, Valid_Dispatch). | every assign | WP 124,1368; SEM 105 |
| G-disp-2 | assignment/worker | Dispatchable(x,w) requires Committed(x), not Ended(x), ImplHash(x) in Offers(w), Requirements(x) subset of Capabilities(w), ValidAssignment. | every assign | WP 689-691; SEM 105 |
| G-disp-3 | assignment/worker | Dispatch matches the exact implementation hash, not just name and version. | every assign | WP 694 |
| G-disp-4 | assignment/worker | assign[x]=(w,e) implies x is not ended and env[x].implHash in offers(w). | every assignment | SEM 133 |
| G-disp-5 | assignment/worker | Epochs only grow; each assign issues a new epoch. | every execution's epoch | SEM 105,133 |
| G-disp-6 | assignment/worker | Fencing: report(w,e,x,op) is applied iff assign[x]=(w,e); a stale-epoch report is rejected (stale) and changes nothing. | every worker report | WP 1401; SEM 106,156 |
| G-disp-7 | assignment/worker | Native progress (emit, resolve, forward, end) is fenced by the current assignment and epoch. | native steps | WP 1377 |
| G-disp-8 | assignment/worker | recover(x) clears the assignment of an execution on a gone worker; x stays open and is dispatched again. | execution on gone worker | SEM 107 |
| G-disp-9 | assignment/worker | After a restart/crash, unassigned committed intents are dispatched again and assignments to gone workers recovered. (liveness) | committed intents | SEM 153-154 |
| G-disp-10 | assignment/worker | A committed intent goes only to the exact bound implementation (never an alternative). | every intent | WP 1368 |
| G-disp-11 | assignment/worker | State fencing and data fencing are separate: the engine rejecting a stale worker's report does not stop writes made with an unexpired credential. | stale workers | WP 808-809; SEM 156-157 |
| G-disp-12 | assignment/worker | disconnect leaves definitions and bindings unchanged. | disconnect | SEM 104 |
| G-disp-13 | assignment/worker | The route is chosen among hosts/workers offering the exact version, runtime requirements and availability. | routing | WP 674-675,683 |
| G-disp-14 | assignment/worker | Native effect failure policy: read-only may be re-executed, idempotent repeatable, deduplicated duplicates prevented by execution identity, non-repeatable not re-executed automatically unless safety is established. | native effects | WP 701-706 |
| G-disp-15 | assignment/worker | Uncertainty after a worker crash is kept as runtime metadata while the logical native execution stays open; no new EffectRef state. | native effects after crash | WP 708-712 |
| G-disp-16 | assignment/worker | (assumption) After a crash or lost reply, external work may have succeeded, failed or still be running; the engine cannot tell without reconcile. | external work | WP 708 |
| G-data-1 | workspace/data | Every workspace grant is within its execution's authorised access: W_grant = W_scope ∩ W_caller ∩ W_binding ∩ W_target. | every grant | WP 123,795-797; SEM 116,134 |
| G-data-2 | workspace/data | Workspace rights are fixed at creation (logical access range immutable) and only narrow. | every execution | WP 307,341,432 |
| G-data-3 | workspace/data | Every grant names the current epoch of its execution instance; grants of live executions belong to the current instance. | every grant | WP 123; SEM 116,1380 |
| G-data-4 | workspace/data | Grants of an ended execution expire. | ended executions | SEM 117 |
| G-data-5 | workspace/data | The logical grant is fixed in the creation commit; short-lived credentials are issued after the commit. | create | WP 436 |
| G-data-6 | workspace/data | The engine never reads or relays bytes of files/objects; bytes live in providers, outside Sigma_Core. | engine | WP 731-732; SEM 51-52 |
| G-data-7 | workspace/data | Agents see workspace metadata and FileRefs only, never file I/O; only native effects use the data interface. | agents | WP 731 |
| G-data-8 | workspace/data | A workspace path in agent data does not fix file contents; reproducibility requires an object or version-pinned FileRef. | workspace paths | WP 726 |
| G-data-9 | workspace/data | Workspace write is atomic per file; create never overwrites; write(if_version) and delete(if_version) are compare-and-set; publish is atomic per file and each file version-checked, not a multi-file transaction. | workspace operations | WP 753-765 |
| G-data-10 | workspace/data | Objects are immutable once published (ObjectId maps to one value). | every object | WP 723; SEM 113 |
| G-data-11 | workspace/data | Object references are stable: an ObjectRef denotes the same value for as long as it exists. | every ObjectRef | WP 1390 |
| G-data-12 | workspace/data | (assumption) Path traversal, symlink escape, cross-workspace access and expired-credential rejection are provider contract, not engine guarantee. | providers | WP 807-808 |
| G-data-13 | workspace/data | (assumption) File contents, external API behaviour and providers' physical computation are not claimed. | providers | WP 1391 |
| G-data-14 | workspace/data | Workspace and effect-declared access method requirements are checked against the grant. | definitions with WorkspaceRequirement | WP 779,791 |
| G-ret-1 | objects/retention | Every object referenced from Sigma_Core (contexts, queues, snapshots, intents, configurations) exists. | every reference | WP 123,913; SEM 134 |
| G-ret-2 | objects/retention | retain[o] equals the number of references (holders) to o. | every object | SEM 114,134 |
| G-ret-3 | objects/retention | Delete(o) implies not Referenced(o); gc(o) only when retain[o]=0. | every GC | WP 913; SEM 115 |
| G-ret-4 | objects/retention | A ref ending is not data deletion: a consumed result's object may stay referenced elsewhere. | refs, objects | WP 914 |
| G-ret-5 | objects/retention | Deleting a receipt never lets an old request id be committed again. | receipt retention | WP 915 |
| G-ret-6 | objects/retention | Definition GC removes only unused versions; definitions of live executions and implementations for recovery are kept. | definition GC | WP 907,119 |
| G-ret-7 | objects/retention | Event retention keeps stream cursors and observation history needed by subscribers. | event retention | WP 909 |
| G-ret-8 | objects/retention | Backup/restore covers the logical state and the objects it needs. | backup | WP 904 |
| G-ret-9 | objects/retention | Retention cleanup is a separate management operation; ended executions allow no logical change. | cleanup | WP 520-521 |
| G-dur-1 | durability/recovery | Every operation is either committed or not across a crash (no partial state). | every operation | SEM 152 |
| G-dur-2 | durability/recovery | After recovery, environments, bindings and caps are as committed (C5, C8). | every recovered execution | SEM 155 |
| G-dur-3 | durability/recovery | Version integrity: recovery keeps the fixed implementation version of each execution. | recovered executions | WP 1403 |
| G-dur-4 | durability/recovery | Restart safety: restarts never duplicate interactions. | restarts | WP 1400 |
| G-dur-5 | durability/recovery | Shutdown safety: stopping the runtime never ends executions logically. | shutdown | WP 1402 |
| G-dur-6 | durability/recovery | Process independence: a PID change never changes an execution identity. | processes | WP 1399 |
| G-dur-7 | durability/recovery | Deployment independence: the same logical rules in every distribution. | deployments | WP 1398 |
| G-dur-8 | durability/recovery | Recovery safety (T6): recovery from a crash reaches a valid state refining the pre-crash state (kept). | crash/recovery | WP 75 |
| G-dur-9 | durability/recovery | Durable refinement: abstract store, per-execution leases, no ABA. | store | WP 75 |
| G-dur-10 | durability/recovery | Commit persists execution, refs, intent and outbox together before routing. | commit | WP 674 |
| G-dur-11 | durability/recovery | Replay reproduces pure computation from recorded inputs and results and never re-runs past external effects. | replay | WP 895 |
| G-dur-12 | durability/recovery | Upgrade and recovery of a running 0.0.2 system is specified (0.0.2 incompatible with 0.0.1). | upgrade | WP 915-916 |
| G-conc-1 | concurrency | An evaluation commit is refused when the view changed (compare against current view); the retry sees the new view. | commits | WP 566 |
| G-conc-2 | concurrency | Races invisible in the view (kill of child that ended but not reflected) are rejected, not applied. | requests | WP 625-627 |
| G-conc-3 | concurrency | One store transaction per operation; commit atomicity by engine and store. | operations | WP 494,502 |
| G-conc-4 | concurrency | Per-file workspace compare-and-set prevents lost updates (if_version). | files | WP 758 |
| G-conc-5 | concurrency | Handled by assignment: at most one current (worker,epoch) per execution. | assign | SEM 38,106 |
| G-conc-6 | concurrency | Stale epoch reports are rejected even when concurrent with a newer assignment. | reports | SEM 106 |
| G-conc-7 | concurrency | Resolved Ready results are listed in id order (x.ready()). | views | WP 584 |
| G-ev-1 | events/streams | Logical stream (events/observations that can affect computation) is durable and follows execution rules. | logical stream | WP 840-841 |
| G-ev-2 | events/streams | Telemetry stream may be lost without affecting semantics; subscribers always know which they read. | telemetry | WP 841-842 |
| G-ev-3 | events/streams | Logs and traces record the system and never create effects or EventRefs. | logs/traces | WP 880 |
| G-ev-4 | events/streams | A client disconnecting never ends an agent; another client may reconnect and continue. | sessions | WP 851 |
| G-ev-5 | events/streams | Final result is completion into a Ready EffectRef; intermediate results are observation events. | results | WP 833-834 |
| G-ev-6 | events/streams | Trigger deduplication and retry contracts are specified. | triggers | WP 855 |
| G-ev-7 | events/streams | Correlation is by execution id, interaction id, request id. | observability | WP 880 |
| G-sched-1 | scheduling/resources | Global validity guarantees logical conservation, not bounded resource use. | resource usage | WP 872 |
| G-sched-2 | scheduling/resources | The engine enforces the resource policy fixed at creation (concurrency, rate, budget, deadline, queue limit, execution limit, backpressure). | every execution | WP 861-872 |
| G-sched-3 | scheduling/resources | Waiting for a rate limit and rejecting for budget/rights violation are different outcomes and both follow existing ref creation and failure rules. | policy outcomes | WP 873-874 |
| G-sched-4 | scheduling/resources | The range of child executions is bounded by the execution limit. | spawn | WP 868 |
| G-sched-5 | scheduling/resources | A committed dispatchable intent is eventually assigned when a capable worker is connected. (liveness) | committed intents | WP 686-697 |
| G-sched-6 | scheduling/resources | Scheduling policy (priority, load balancing) never changes logical outcomes of rules. | scheduling | WP 683,872 |
