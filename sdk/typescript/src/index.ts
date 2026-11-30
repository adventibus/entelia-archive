// entelia's TypeScript SDK for worker protocol 3 (docs/protocol.md): agents declared as graphs of
// states, effects with a declared policy, and a worker that runs both for an engine. The engine
// owns every decision; a state's handler only reads the run's frozen snapshot and returns one
// transition, which the engine validates and commits.
//
//   const add = defineEffect({
//     name: "math:add", version: "1.0.0", policy: "read_only",
//     inputSchema: { type: "object", properties: { a: { type: "number" }, b: { type: "number" } }, required: ["a", "b"] },
//     handler: ({ a, b }) => a + b,
//   });
//   const plus = effectRef("math:add", "^1");
//   const adder = defineAgent({
//     name: "demo:add", version: "1.0.0", imports: { plus }, start: "add",
//     states: {
//       add: state({ to: ["done"], uses: { plus: 1 } }, (ctx) => ctx.emit(plus({ a: ctx.input.a, b: ctx.input.b }), { label: "sum", to: "done" })),
//       done: state({ to: [FINISH, FAIL] }, (ctx) => {
//         const s = ctx.promises("sum");
//         if (!s.allResolved) return ctx.pending();
//         return s.at(0).ok ? ctx.finish(s.at(0).value) : ctx.fail(s.at(0).error);
//       }),
//     },
//   });
//   await new Worker({ url, agents: [adder], effects: [add] }).run();

import { createHash, createHmac, randomUUID } from "node:crypto";
import { mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import { hostname } from "node:os";
import { dirname, join as joinPath, posix, relative, sep } from "node:path";

export const PROTOCOL = "3";
export const SDK = "entelia-typescript";
export const SDK_VERSION = "0.0.5";

export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Data = Record<string, any>;

// ---- canonical JSON, digests ------------------------------------------------------------------

/** Canonical JSON (the same bytes in every SDK): sorted keys, no whitespace, integral numbers
 * without a fraction. */
export function canonical(value: unknown): string {
  if (value === null || typeof value !== "object") {
    if (typeof value === "number" && !Number.isFinite(value)) throw new Error("JSON has no NaN or Infinity");
    return JSON.stringify(value ?? null);
  }
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  const keys = Object.keys(value as Data).filter((k) => (value as Data)[k] !== undefined).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonical((value as Data)[k])}`).join(",")}}`;
}

export const sha256 = (data: string | Uint8Array): string => createHash("sha256").update(data).digest("hex");
/** Hex SHA-256 of a value's canonical JSON. */
export const digest = (value: unknown): string => sha256(canonical(value));
/** A new operation id: the engine answers a repeated operation with its first answer. */
export const operation = (): string => randomUUID().replaceAll("-", "");

// ---- objects and workspaces (grants) ---------------------------------------------------------

export async function putObject(grant: Data, data: Uint8Array | string): Promise<void> {
  if (grant.method === "path") {
    await mkdir(dirname(grant.path), { recursive: true });
    const partial = `${grant.path}.${operation().slice(0, 8)}.partial`;
    await writeFile(partial, data);
    await rename(partial, grant.path);
  } else if (grant.method === "s3-presigned") {
    const res = await fetch(grant.url, { method: "PUT", body: typeof data === "string" ? data : Buffer.from(data) });
    if (!res.ok) throw new Error(`object write: ${res.status}`);
  } else throw new Error(`cannot write an object granted by ${grant.method}`);
}

export async function getObject(grant: Data): Promise<Buffer> {
  if (grant.method === "path") return readFile(grant.path);
  if (grant.method === "s3-presigned") {
    const res = await fetch(grant.url);
    if (!res.ok) throw new Error(`object read: ${res.status}`);
    return Buffer.from(await res.arrayBuffer());
  }
  throw new Error(`cannot read an object granted by ${grant.method}`);
}

function s3Headers(method: string, url: URL, region: string, body: Uint8Array): Record<string, string> {
  const keyId = process.env.AWS_ACCESS_KEY_ID;
  const secret = process.env.AWS_SECRET_ACCESS_KEY;
  if (!keyId || !secret) return {};
  const payload = sha256(body);
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+/, "");
  const day = stamp.slice(0, 8);
  const headers: Record<string, string> = { host: url.host, "x-amz-content-sha256": payload, "x-amz-date": stamp };
  if (process.env.AWS_SESSION_TOKEN) headers["x-amz-security-token"] = process.env.AWS_SESSION_TOKEN;
  const q = (s: string) => encodeURIComponent(s).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
  const query = [...url.searchParams.entries()].map(([k, v]) => `${q(k)}=${q(v)}`).sort().join("&");
  const names = Object.keys(headers).sort();
  const canonicalRequest = [method, url.pathname.split("/").map((p) => q(decodeURIComponent(p))).join("/"), query,
    names.map((n) => `${n}:${headers[n]}\n`).join(""), names.join(";"), payload].join("\n");
  const scope = `${day}/${region}/s3/aws4_request`;
  const toSign = ["AWS4-HMAC-SHA256", stamp, scope, sha256(canonicalRequest)].join("\n");
  const hmac = (k: Buffer | string, m: string) => createHmac("sha256", k).update(m).digest();
  const k = hmac(hmac(hmac(hmac(`AWS4${secret}`, day), region), "s3"), "aws4_request");
  headers.authorization = `AWS4-HMAC-SHA256 Credential=${keyId}/${scope}, SignedHeaders=${names.join(";")}, Signature=${createHmac("sha256", k).update(toSign).digest("hex")}`;
  delete headers.host;
  return headers;
}

/** A granted workspace prefix: what an effect may read (and write, with a write grant). */
export class Workspace {
  readonly id: string;
  readonly access: string;
  readonly grant: Data;
  constructor(grant: Data) {
    this.grant = grant;
    this.id = grant.workspace ?? "";
    this.access = grant.access ?? "read";
    if (!["path", "s3-credentials"].includes(grant.method)) throw new Error(`cannot use a workspace granted by ${grant.method}`);
  }
  private clean(path: string): string {
    const parts = path.split("/");
    if (!path || path.startsWith("/") || parts.some((p) => p === ".." || p === "")) throw new Error(`${path} is not a relative path inside the workspace`);
    return parts.join("/");
  }
  private writable(): void {
    if (this.access !== "write") throw new Error("this workspace is granted for reading only");
  }
  private async s3(method: string, key: string, body: Uint8Array = new Uint8Array(), query = ""): Promise<Response> {
    const url = new URL(`${String(this.grant.endpoint).replace(/\/$/, "")}/${this.grant.bucket}/${key.split("/").map(encodeURIComponent).join("/")}${query ? `?${query}` : ""}`);
    const headers = s3Headers(method, url, this.grant.region || "us-east-1", body);
    return fetch(url, { method, headers, body: method === "PUT" ? Buffer.from(body) : undefined });
  }
  get root(): string {
    if (this.grant.method !== "path") throw new Error("this workspace is not on a shared filesystem");
    return this.grant.path;
  }
  async read(path: string): Promise<Buffer> {
    const clean = this.clean(path);
    if (this.grant.method === "path") return readFile(joinPath(this.root, clean));
    const res = await this.s3("GET", this.grant.prefix + clean);
    if (!res.ok) throw new Error(`read ${path}: ${res.status}`);
    return Buffer.from(await res.arrayBuffer());
  }
  async readText(path: string): Promise<string> {
    return (await this.read(path)).toString("utf8");
  }
  async write(path: string, data: string | Uint8Array): Promise<void> {
    this.writable();
    const clean = this.clean(path);
    const bytes = typeof data === "string" ? Buffer.from(data) : data;
    if (this.grant.method === "path") {
      const target = joinPath(this.root, clean);
      await mkdir(dirname(target), { recursive: true });
      await writeFile(target, bytes);
      return;
    }
    const res = await this.s3("PUT", this.grant.prefix + clean, bytes);
    if (!res.ok) throw new Error(`write ${path}: ${res.status}`);
  }
  async exists(path: string): Promise<boolean> {
    const clean = this.clean(path);
    if (this.grant.method === "path") return stat(joinPath(this.root, clean)).then(() => true, () => false);
    return (await this.s3("HEAD", this.grant.prefix + clean)).status === 200;
  }
  async delete(path: string): Promise<void> {
    this.writable();
    const clean = this.clean(path);
    if (this.grant.method === "path") return rm(joinPath(this.root, clean), { force: true });
    await this.s3("DELETE", this.grant.prefix + clean);
  }
  async list(prefix = ""): Promise<string[]> {
    if (this.grant.method === "path") {
      const found: string[] = [];
      const walk = async (dir: string) => {
        for (const entry of await readdir(dir, { withFileTypes: true }).catch(() => [])) {
          const full = joinPath(dir, entry.name);
          if (entry.isDirectory()) await walk(full);
          else found.push(relative(this.root, full).split(sep).join(posix.sep));
        }
      };
      await walk(this.root);
      return found.filter((f) => f.startsWith(prefix)).sort();
    }
    const res = await this.s3("GET", "", undefined, `list-type=2&prefix=${encodeURIComponent(this.grant.prefix + prefix)}`);
    const xml = await res.text();
    return [...xml.matchAll(/<Key>([^<]*)<\/Key>/g)].map((m) => m[1].slice(this.grant.prefix.length)).sort();
  }
}

// ---- agents: imports, calls, states -----------------------------------------------------------

export const FINISH = "finish";
export const FAIL = "fail";

/** An agent definition that does not follow the rules. */
export class AgentDefinitionError extends TypeError {
  override name = "AgentDefinitionError";
}

/** One invocation of an effect import, as an item of `ctx.emit`. `ref` is resolved to its alias
 * by the agent that imports it. */
export class Call {
  readonly alias: string | null;
  readonly ref: EffectRef | null;
  readonly args: Data;
  constructor(alias: string | null, args: Data, ref: EffectRef | null = null) {
    this.alias = alias;
    this.args = args;
    this.ref = ref;
  }
}

/** A timer, as an item of `ctx.emit` (its promise resolves ok when it fires). */
export class Timer {
  readonly seconds: number;
  constructor(seconds: number) {
    this.seconds = seconds;
  }
  item(): Data {
    return { kind: "timer", seconds: this.seconds };
  }
}

/** One child of an agent import, as an item of `ctx.spawn`. */
export class Child {
  readonly alias: string | null;
  readonly ref: AgentRef | null;
  readonly input: Data;
  constructor(alias: string | null, input: Data, ref: AgentRef | null = null) {
    this.alias = alias;
    this.input = input;
    this.ref = ref;
  }
}

export const timer = (seconds: number): Timer => new Timer(seconds);
/** An invocation of the effect imported as `alias`. */
export const call = (alias: string, args: Data = {}): Call => new Call(alias, args);
/** A child of the agent imported as `alias`. */
export const child = (alias: string, input: Data = {}): Child => new Child(alias, input);

/** An effect an agent imports; calling it describes an invocation for `ctx.emit`. */
export interface EffectRef {
  (args?: Data): Call;
  readonly kind: "effect";
  readonly name: string;
  readonly range: string;
}

/** An agent an agent imports; calling it describes a child for `ctx.spawn`. */
export interface AgentRef {
  (input?: Data): Child;
  readonly kind: "agent";
  readonly name: string;
  readonly range: string;
}

export type ImportRef = EffectRef | AgentRef;

function refOf<T>(fn: Function, kind: string, name: string, range: string): T {
  // a function's own `name` is read-only: define the ref's fields over it
  return Object.defineProperties(fn, {
    kind: { value: kind, enumerable: true },
    name: { value: name, enumerable: true },
    range: { value: range, enumerable: true },
  }) as T;
}

export function effectRef(name: string, range = "*"): EffectRef {
  const ref: EffectRef = refOf((args: Data = {}) => new Call(null, args, ref), "effect", name, range);
  return ref;
}

export function agentRef(name: string, range = "*"): AgentRef {
  const ref: AgentRef = refOf((input: Data = {}) => new Child(null, input, ref), "agent", name, range);
  return ref;
}

export type Handler = (ctx: Context) => Transition | Promise<Transition>;

export interface StateDecl {
  /** The states it may go to (and FINISH, FAIL). */
  to: string[];
  /** The imports it may start, with a maximum per transition. */
  uses?: Record<string, number>;
}

export interface StateSpec {
  to: string[];
  uses: Record<string, number>;
  handler: Handler;
}

/** Declare a state: what it MAY do (`to`, `uses`), and the handler that decides. */
export function state(decl: StateDecl, handler: Handler): StateSpec {
  return { to: [...decl.to], uses: { ...(decl.uses ?? {}) }, handler };
}

export type WorkspaceAccess = "none" | "read" | "write";
const WORKSPACE_ACCESS = ["none", "read", "write"];

export interface AgentSpec {
  name: string;
  version?: string;
  description?: string;
  workspace?: WorkspaceAccess;
  inputSchema?: Data | null;
  imports?: Record<string, ImportRef>;
  start: string;
  states: Record<string, StateSpec>;
}

export interface AgentDefinition {
  readonly name: string;
  readonly version: string;
  readonly description: string;
  readonly workspace: WorkspaceAccess;
  readonly inputSchema: Data | null;
  readonly imports: Readonly<Record<string, ImportRef>>;
  readonly start: string;
  readonly states: Readonly<Record<string, StateSpec>>;
  /** The import alias of a ref this agent imports. */
  aliasOf(ref: ImportRef): string | undefined;
  /** The canonical definition (the same bytes from every SDK). */
  definition(): Data;
  canonical(): string;
  digest(): string;
}

/** Declare an agent: a graph of states. Checked here with clear messages; the engine compiles
 * the definition again. */
export function defineAgent(spec: AgentSpec): AgentDefinition {
  const who = spec.name || "an agent";
  const fail = (m: string): never => {
    throw new AgentDefinitionError(m);
  };
  if (!spec.name) fail("an agent has a name");
  const workspace = spec.workspace ?? "none";
  if (!WORKSPACE_ACCESS.includes(workspace)) fail(`${who}.workspace is one of ${WORKSPACE_ACCESS.join(", ")}`);
  const imports = { ...(spec.imports ?? {}) };
  const states = { ...spec.states };
  const names = Object.keys(states);
  if (!names.length) fail(`${who} has no state`);
  if (!names.includes(spec.start)) fail(`${who}: start ${JSON.stringify(spec.start)} is not a state`);
  for (const [s, decl] of Object.entries(states)) {
    if (s === FINISH || s === FAIL || s.startsWith("_")) fail(`${who}: ${JSON.stringify(s)} is reserved, not a state name`);
    if (!decl.to.length) fail(`${who}.${s}: a state goes somewhere (to: [...])`);
    for (const t of decl.to) {
      if (!(t in states) && t !== FINISH && t !== FAIL) fail(`${who}.${s}: to ${JSON.stringify(t)} is not a state, FINISH or FAIL`);
    }
    for (const [a, n] of Object.entries(decl.uses)) {
      if (!(a in imports)) fail(`${who}.${s}: uses ${JSON.stringify(a)}, which is not an import`);
      if (!Number.isInteger(n) || n < 1) fail(`${who}.${s}: the maximum for ${JSON.stringify(a)} is at least 1`);
    }
  }
  const definition = (): Data => ({
    kind: "agent",
    name: spec.name,
    version: spec.version ?? "0.1.0",
    description: spec.description ?? "",
    workspace,
    input_schema: spec.inputSchema ?? null,
    imports: Object.fromEntries(Object.keys(imports).sort().map((a) => [a, { [imports[a].kind]: imports[a].name, range: imports[a].range }])),
    start: spec.start,
    states: Object.fromEntries(Object.entries(states).map(([s, d]) => [s, { to: [...d.to], uses: { ...d.uses } }])),
  });
  return {
    name: spec.name,
    version: spec.version ?? "0.1.0",
    description: spec.description ?? "",
    workspace,
    inputSchema: spec.inputSchema ?? null,
    imports,
    start: spec.start,
    states,
    aliasOf: (ref) => Object.keys(imports).find((a) => imports[a] === ref),
    definition,
    canonical: () => canonical(definition()),
    digest: () => `sha256:${digest(definition())}`,
  };
}

// ---- join conditions --------------------------------------------------------------------------

/** The engine's order of promise ids: agent, then step and position as numbers. */
export function pidOrder(pid: string): [string, number, number] {
  const at = pid.lastIndexOf("/");
  const agent = at < 0 ? "" : pid.slice(0, at);
  const rest = pid.slice(at + 1);
  const dot = rest.indexOf(".");
  const step = dot < 0 ? rest : rest.slice(0, dot);
  const n = dot < 0 ? "" : rest.slice(dot + 1);
  return [agent, Number(step || 0), Number(n || 0)];
}

function compareTuples(a: (string | number)[], b: (string | number)[]): number {
  for (let i = 0; i < Math.min(a.length, b.length); i++) {
    if (a[i] < b[i]) return -1;
    if (a[i] > b[i]) return 1;
  }
  return a.length - b.length;
}

const byPid = (a: string, b: string) => compareTuples(pidOrder(a), pidOrder(b));

export type KindFilter = "effect" | "child" | "timer";
export type JoinedFilter = "any" | "unjoined" | "joined";

/** A label (or, without one, ids across the agent's labels), filtered by kind and joined,
 * optionally narrowed to ids. The engine refuses ids that are not the agent's own promises. */
export class Selection {
  readonly label: string | null;
  readonly kind: KindFilter | null;
  readonly joined: JoinedFilter;
  readonly ids: string[] | null;
  constructor(label: string | null, kind: KindFilter | null = null, joined: JoinedFilter = "any", ids: string[] | null = null) {
    if (label === null && (ids === null || ids.length === 0)) throw new Error("a selection names a label or at least one id");
    this.label = label;
    this.kind = kind;
    this.joined = joined;
    this.ids = ids;
  }
  wire(): Data {
    return { label: this.label, kind: this.kind, joined: this.joined, ids: this.ids === null ? null : [...this.ids].sort(byPid) };
  }
}

/** Anything a condition accepts as a selection: a label, a `ctx.promises(...)` view, a Selection. */
export type Selectable = string | Selection | { selection(): Selection };

export function selection(sel: Selectable): Selection {
  if (sel instanceof Selection) return sel;
  if (typeof sel === "string") return new Selection(sel);
  if (sel && typeof (sel as any).selection === "function") return (sel as any).selection();
  throw new TypeError(`not a selection: ${String(sel)} (a label, ctx.promises(...), or a Selection)`);
}

/** Rules combined with one operator (conditions are flat). */
export class Cond {
  readonly comb: "and" | "or";
  readonly rules: Rule[];
  constructor(comb: "and" | "or", rules: Rule[]) {
    this.comb = comb;
    this.rules = rules;
  }
  and(other: Cond): Cond {
    return combine("and", this, other);
  }
  or(other: Cond): Cond {
    return combine("or", this, other);
  }
  wire(): Data {
    return { comb: this.comb, rules: this.rules.map((r) => r.rule()) };
  }
}

function combine(comb: "and" | "or", a: Cond, b: Cond): Cond {
  for (const c of [a, b]) {
    if (c.rules.length > 1 && c.comb !== comb) throw new Error("conditions are flat: combine rules with and or with or, not both");
  }
  return new Cond(comb, [...a.rules, ...b.rules]);
}

/** Every condition combined with and. */
export const and = (first: Cond, ...rest: Cond[]): Cond => rest.reduce((c, x) => combine("and", c, x), first);
/** Every condition combined with or. */
export const or = (first: Cond, ...rest: Cond[]): Cond => rest.reduce((c, x) => combine("or", c, x), first);

/** One rule; also a one-rule condition. */
export class Rule extends Cond {
  readonly op: "all" | "any" | "first" | "quorum";
  readonly sel: Selection;
  readonly n: number | null;
  constructor(op: "all" | "any" | "first" | "quorum", sel: Selectable, n: number | null = null) {
    super("and", []);
    this.op = op;
    this.n = n;
    this.sel = selection(sel);
    this.rules.push(this);
  }
  rule(): Data {
    const out: Data = { op: this.op, sel: this.sel.wire() };
    if (this.op === "quorum") out.n = this.n;
    return out;
  }
}

/** Every promise in the selection resolved; takes all of them. */
export const All = (sel: Selectable): Rule => new Rule("all", sel);
/** At least one resolved; takes the resolved ones. */
export const Any = (sel: Selectable): Rule => new Rule("any", sel);
/** At least one resolved ok; takes the ok one resolved earliest. */
export const First = (sel: Selectable): Rule => new Rule("first", sel);
/** At least n resolved ok; takes the n ok ones resolved earliest. */
export function Quorum(n: number, sel: Selectable): Rule {
  if (n < 1) throw new Error("a quorum is at least 1");
  return new Rule("quorum", sel, n);
}

// ---- the context of a step ----------------------------------------------------------------------

/** A transition the state's declaration does not allow (reported to the engine as a fault). */
export class TransitionError extends Error {
  override name = "TransitionError";
}

/** One transition (or pending): what a handler returns. */
export class Transition {
  readonly body: Data;
  constructor(body: Data) {
    this.body = body;
  }
  get pending(): boolean {
    return this.body.kind === "pending";
  }
}

export type Status = "pending" | "ok" | "fail" | "unknown" | "cancelled";

/** One promise as the run's snapshot froze it. */
export class PromiseView {
  id = "";
  kind = "";
  status: Status = "pending";
  label = "";
  value: any = null;
  error: any = null;
  joined: number | null = null;
  rs = 0;
  created: Data = {};
  child: string | null = null;
  args: any = null;
  effect: string | null = null;
  constructor(fields: Partial<PromiseView>) {
    Object.assign(this, fields);
  }
  get resolved(): boolean {
    return this.status !== "pending";
  }
  get ok(): boolean {
    return this.status === "ok";
  }
  get isJoined(): boolean {
    return this.joined !== null && this.joined !== undefined;
  }
}

/** A view of the snapshot's promises: one label (or ids across labels), filtered. */
export class Promises implements Iterable<PromiseView> {
  readonly items: PromiseView[];
  readonly label: string | null;
  readonly kind: KindFilter | null;
  readonly joinedFilter: JoinedFilter;
  readonly narrowed: boolean;
  constructor(items: PromiseView[], label: string | null, kind: KindFilter | null = null, joinedFilter: JoinedFilter = "any", narrowed = false) {
    this.items = [...items].sort((a, b) => byPid(a.id, b.id));
    this.label = label;
    this.kind = kind;
    this.joinedFilter = joinedFilter;
    this.narrowed = narrowed;
  }
  private with(items: PromiseView[], kw: { kind?: KindFilter; joinedFilter?: JoinedFilter; narrowed?: boolean }): Promises {
    return new Promises(items, this.label, kw.kind ?? this.kind, kw.joinedFilter ?? this.joinedFilter, kw.narrowed ?? this.narrowed);
  }
  // filters
  get effects(): Promises {
    return this.with(this.items.filter((p) => p.kind === "effect"), { kind: "effect" });
  }
  get children(): Promises {
    return this.with(this.items.filter((p) => p.kind === "child"), { kind: "child" });
  }
  get timers(): Promises {
    return this.with(this.items.filter((p) => p.kind === "timer"), { kind: "timer" });
  }
  /** The latest timer of this view (null if there is none). */
  get timer(): PromiseView | null {
    const ts = this.timers.items;
    return ts.length ? ts[ts.length - 1] : null;
  }
  unjoined(): Promises {
    return this.with(this.items.filter((p) => !p.isJoined), { joinedFilter: "unjoined" });
  }
  joined(): Promises {
    return this.with(this.items.filter((p) => p.isJoined), { joinedFilter: "joined" });
  }
  resolved(): Promises {
    return this.with(this.items.filter((p) => p.resolved), { narrowed: true });
  }
  ok(): Promises {
    return this.with(this.items.filter((p) => p.ok), { narrowed: true });
  }
  createdIn(state: string): Promises {
    return this.with(this.items.filter((p) => p.created?.state === state), { narrowed: true });
  }
  since(step: number): Promises {
    return this.with(this.items.filter((p) => (p.created?.step ?? 0) >= step), { narrowed: true });
  }
  // summaries
  get allResolved(): boolean {
    return this.items.every((p) => p.resolved);
  }
  get okCount(): number {
    return this.items.filter((p) => p.ok).length;
  }
  get openCount(): number {
    return this.items.filter((p) => !p.resolved).length;
  }
  get ids(): string[] {
    return this.items.map((p) => p.id);
  }
  get length(): number {
    return this.items.length;
  }
  values(): any[] {
    return this.items.map((p) => p.value);
  }
  at(i: number): PromiseView {
    const p = this.items.at(i);
    if (!p) throw new RangeError(`no promise at ${i} of ${this.label ?? "these promises"}`);
    return p;
  }
  selection(): Selection {
    const ids = this.narrowed ? this.ids : null;
    if (this.label === null && (ids === null || ids.length === 0)) throw new Error("a selection names a label or ids: ctx.promises(label) or ctx.promises(null, ids)");
    return new Selection(this.label, this.kind, this.joinedFilter, ids);
  }
  [Symbol.iterator](): Iterator<PromiseView> {
    return this.items[Symbol.iterator]();
  }
}

const SIGNALS = ["STOP", "CONT", "TERM", "KILL"];

export interface Consume {
  /** Promises (or their ids) this transition consumes. */
  consume?: (string | { id: string })[];
}

/** The context of one run of one state: the frozen snapshot, and the transitions it may return.
 * Reads never end the handler; every transition does (return it). */
export class Context {
  readonly task: Data;
  readonly run: string;
  readonly agent: string;
  readonly state: string;
  readonly step: number;
  readonly input: any;
  /** The agent's data; committed as its next context with the transition. */
  data: Data;
  readonly imports: Data;
  readonly workspace: Data | null;
  readonly declaration: Data;
  readonly seq: number;
  readonly messages: Data[];
  /** What activated this run: the resolutions since the agent's last run, in order
   * (`{kind: "resolved", promise, status, seq}`). None: it entered its state, a message arrived, or CONT. */
  readonly events: Data[];
  private readonly all: Map<string, PromiseView> = new Map();
  private readonly definition: AgentDefinition | null;

  constructor(task: Data, values: Record<string, any> = {}, definition: AgentDefinition | null = null) {
    this.task = task;
    this.definition = definition;
    this.run = task.run;
    this.agent = task.agent;
    this.state = task.state;
    this.step = task.step;
    this.input = task.input ?? null;
    this.data = structuredClone(task.data ?? {});
    this.imports = task.imports ?? {};
    this.workspace = task.workspace ?? null;
    this.declaration = task.declaration ?? {};
    const snap = task.snapshot ?? {};
    this.seq = snap.seq ?? 0;
    this.messages = [...(snap.messages ?? [])];
    this.events = [...(snap.events ?? [])];
    for (const [pid, p] of Object.entries<Data>(snap.promises ?? {})) {
      this.all.set(pid, new PromiseView({
        id: pid, kind: p.kind ?? "", status: p.status ?? "pending", label: p.label ?? "",
        value: pid in values ? values[pid] : inline(p.value), error: p.error ?? null, joined: p.joined ?? null,
        rs: p.rs ?? 0, created: p.created ?? {}, child: p.child ?? null, args: p.args ?? null, effect: p.effect ?? null,
      }));
    }
  }

  // ---- reads ----
  /** The snapshot's promises of a label (or the given ids). */
  promises(label: string | null = null, ids: string[] | null = null): Promises {
    let items = [...this.all.values()];
    if (label !== null) items = items.filter((p) => p.label === label);
    if (ids !== null) {
      const wanted = new Set(ids);
      // an id this run cannot see (unknown, another agent's, dropped) is an error, never silently
      // left out: a selection must not shrink unseen
      const seen = new Set(items.map((p) => p.id));
      const unseen = [...wanted].filter((id) => !seen.has(id)).sort();
      if (unseen.length) {
        throw new TransitionError(`no promise ${unseen.join(", ")} ${label !== null ? `in label ${JSON.stringify(label)}` : "in this agent's labels"}`);
      }
      items = items.filter((p) => wanted.has(p.id));
    }
    return new Promises(items, label, null, "any", ids !== null);
  }

  /** The joined promises of a label, in id order: each with its status, value and error
   * (`ctx.results("search").filter((r) => r.ok).map((r) => r.value)`). */
  results(label: string): PromiseView[] {
    return this.promises(label).items.filter((p) => p.isJoined);
  }

  private members(sel: Selection): PromiseView[] {
    return [...this.all.values()].filter((p) =>
      (sel.label === null || p.label === sel.label)
      && (sel.kind === null || p.kind === sel.kind)
      && !(sel.joined === "unjoined" && p.isJoined)
      && !(sel.joined === "joined" && !p.isJoined)
      && (sel.ids === null || sel.ids.includes(p.id)));
  }

  /** Whether a condition holds on the snapshot, and what a join would record (the engine's rules). */
  evaluate(cond: Cond): [boolean, string[]] {
    const earliest = (ps: PromiseView[], n: number) =>
      [...ps].sort((a, b) => compareTuples([a.rs, ...pidOrder(a.id).slice(1)], [b.rs, ...pidOrder(b.id).slice(1)])).slice(0, n).map((p) => p.id);
    const holds: boolean[] = [];
    const taken: string[] = [];
    for (const r of cond.rules) {
      const ms = this.members(r.sel);
      const res = ms.filter((p) => p.resolved);
      const ok = res.filter((p) => p.ok);
      let h: boolean;
      let t: string[];
      if (r.op === "all") [h, t] = [res.length === ms.length, ms.map((p) => p.id)];
      else if (r.op === "any") [h, t] = [res.length > 0, res.map((p) => p.id)];
      else if (r.op === "first") [h, t] = [ok.length > 0, earliest(ok, 1)];
      else [h, t] = [ok.length >= (r.n || 1), earliest(ok, r.n || 1)];
      holds.push(h);
      if (h) for (const x of t) if (!taken.includes(x)) taken.push(x);
    }
    // the rule picks among all members; a join records only those not joined before
    return [cond.comb === "and" ? holds.every(Boolean) : holds.some(Boolean), taken.filter((x) => !this.all.get(x)?.isJoined)];
  }

  joinable(cond: Cond): boolean {
    return this.evaluate(cond)[0];
  }

  // ---- transitions (each ends the handler) ----
  private checkTarget(to: string): void {
    const allowed: string[] | undefined = this.declaration.to;
    if (allowed && !allowed.includes(to)) {
      throw new TransitionError(`state ${this.state} may not go to ${JSON.stringify(to)} (declared: ${JSON.stringify(allowed)})`);
    }
  }

  private checkUses(aliases: string[]): void {
    const uses: Record<string, number> = this.declaration.uses ?? {};
    const counts = new Map<string, number>();
    for (const a of aliases) counts.set(a, (counts.get(a) ?? 0) + 1);
    for (const [a, n] of counts) {
      if (!(a in uses)) throw new TransitionError(`state ${this.state} does not declare uses ${JSON.stringify(a)}`);
      if (n > uses[a]) throw new TransitionError(`state ${this.state} may start at most ${uses[a]} of ${JSON.stringify(a)}, not ${n}`);
    }
  }

  private alias(x: Call | Child): string {
    if (x.alias !== null) return x.alias;
    const ref = x.ref!;
    const found = this.definition?.aliasOf(ref);
    if (found !== undefined) return found;
    // without the agent at hand: the import of the same kind and name in the task
    const named = Object.entries<Data>(this.imports).filter(([, v]) => v[ref.kind] === ref.name).map(([a]) => a);
    if (named.length === 1) return named[0];
    throw new TransitionError(`${ref.kind} ${ref.name} is not an import of this agent`);
  }

  private t(to: string, action: Data, consume: Consume["consume"]): Transition {
    const ids = (consume ?? []).map((m) => (typeof m === "string" ? m : m.id));
    return new Transition({ kind: "transition", transition: { to, action, ctx: this.data, consume: ids } });
  }

  /** Go to a state. */
  go(to: string, options: Consume = {}): Transition {
    this.checkTarget(to);
    return this.t(to, { kind: "go" }, options.consume);
  }

  /** Start effect invocations and timers under a label, and go to a state. */
  emit(items: Call | Timer | (Call | Timer)[], options: { label: string; to: string } & Consume): Transition {
    const list = Array.isArray(items) ? items : [items];
    for (const it of list) {
      if (!(it instanceof Call) && !(it instanceof Timer)) throw new TransitionError(`emit takes effect calls and timers, not ${JSON.stringify(it)}`);
    }
    this.checkTarget(options.to);
    const wire = list.map((it) => (it instanceof Timer ? it.item() : { kind: "effect", import: this.alias(it), args: it.args }));
    this.checkUses(wire.filter((w) => w.kind === "effect").map((w) => w.import as string));
    return this.t(options.to, { kind: "emit", label: options.label, items: wire }, options.consume);
  }

  /** Start children under a label, and go to a state. */
  spawn(children: Child | Child[], options: { label: string; to: string } & Consume): Transition {
    const list = Array.isArray(children) ? children : [children];
    for (const c of list) {
      if (!(c instanceof Child)) throw new TransitionError(`spawn takes agent calls, not ${JSON.stringify(c)}`);
    }
    this.checkTarget(options.to);
    const wire = list.map((c) => ({ import: this.alias(c), input: c.input }));
    this.checkUses(wire.map((w) => w.import));
    return this.t(options.to, { kind: "spawn", label: options.label, children: wire }, options.consume);
  }

  /** Join what a condition takes, and go to a state (the condition must hold). */
  join(cond: Cond, options: { to: string } & Consume): Transition {
    this.checkTarget(options.to);
    if (!this.joinable(cond)) throw new TransitionError("the join's condition does not hold on this run's snapshot (check ctx.joinable first)");
    return this.t(options.to, { kind: "join", cond: cond.wire() }, options.consume);
  }

  cancel(sel: Selectable, options: { to: string } & Consume): Transition {
    this.checkTarget(options.to);
    return this.t(options.to, { kind: "cancel", sel: selection(sel).wire() }, options.consume);
  }

  signal(sel: Selectable, sig: "STOP" | "CONT" | "TERM" | "KILL", options: { to: string } & Consume): Transition {
    if (!SIGNALS.includes(sig)) throw new TransitionError("a signal is STOP, CONT, TERM or KILL");
    this.checkTarget(options.to);
    return this.t(options.to, { kind: "signal", sel: selection(sel).wire(), sig }, options.consume);
  }

  drop(sel: Selectable, options: { to: string } & Consume): Transition {
    this.checkTarget(options.to);
    return this.t(options.to, { kind: "drop", sel: selection(sel).wire() }, options.consume);
  }

  finish(result: unknown = null, options: Consume = {}): Transition {
    this.checkTarget(FINISH);
    return this.t(FINISH, { kind: "finish", result: result ?? null }, options.consume);
  }

  fail(error: unknown = null, options: Consume = {}): Transition {
    this.checkTarget(FAIL);
    return this.t(FAIL, { kind: "fail", error: error ?? null }, options.consume);
  }

  pending(): Transition {
    return new Transition({ kind: "pending" });
  }
}

function inline(v: any): any {
  if (v && typeof v === "object" && !Array.isArray(v) && "inline" in v) return v.inline;
  return null;
}

// ---- effects ---------------------------------------------------------------------------------

export type Policy = "read_only" | "idempotent" | "deduplicated" | "non_repeatable";
export const POLICIES: Policy[] = ["read_only", "idempotent", "deduplicated", "non_repeatable"];

/** An effect failed; `kind` classifies it (failed, invalid, unavailable, refused, blocked, indeterminate). */
export class EffectError extends Error {
  override name = "EffectError";
  readonly kind: string;
  readonly details: Json;
  constructor(message: string, kind = "failed", details: Json = null) {
    super(message);
    this.kind = kind;
    this.details = details;
  }
  toJSON(): Data {
    return { class: this.kind, message: this.message, details: this.details };
  }
}

/** What an effect sees of its invocation. */
export class EffectContext {
  readonly invocation: string;
  readonly effect: string;
  readonly version: string;
  readonly key: string;
  readonly run: string;
  readonly attempt: number;
  readonly args: Data;
  readonly workspace: Workspace | null;
  private readonly report: (message: string, fraction: number | null) => void;
  /** @internal */
  cancelRequested = false;
  constructor(fields: { invocation: string; effect: string; version: string; key: string; run: string; attempt: number; args?: Data;
    workspace?: Workspace | null; progress?: (message: string, fraction: number | null) => void }) {
    this.invocation = fields.invocation;
    this.effect = fields.effect;
    this.version = fields.version;
    this.key = fields.key;
    this.run = fields.run;
    this.attempt = fields.attempt;
    this.args = fields.args ?? {};
    this.workspace = fields.workspace ?? null;
    this.report = fields.progress ?? (() => undefined);
  }
  /** The agent cancelled this invocation (a request: stop if you can). */
  get cancelled(): boolean {
    return this.cancelRequested;
  }
  /** The agent that started the invocation. */
  get agent(): string {
    const at = this.invocation.lastIndexOf("/");
    return at < 0 ? "" : this.invocation.slice(0, at);
  }
  progress(message: string, fraction: number | null = null): void {
    this.report(message, fraction);
  }
}

/** A reconcile answer: the key was applied; this is that execution's result (or failure). */
export class Applied {
  readonly result: unknown;
  readonly failed: boolean;
  constructor(result: unknown = null, failed = false) {
    this.result = result;
    this.failed = failed;
  }
}

/** A reconcile answer: the key was never applied, and the provider now refuses it. */
export class Absent {}

export interface EffectSpec {
  name: string;
  version?: string;
  policy: Policy;
  workspace?: WorkspaceAccess;
  timeout?: number;
  description?: string;
  inputSchema?: Data;
  outputSchema?: Data | null;
  handler(args: Data, ctx: EffectContext): unknown;
  /** Ask the provider what became of a key (declares `reconcile: true`). */
  reconcile?(ctx: EffectContext): Applied | Absent | Promise<Applied | Absent>;
}

export interface EffectDefinition {
  readonly name: string;
  readonly version: string;
  readonly policy: Policy;
  readonly workspace: WorkspaceAccess;
  readonly timeout: number;
  readonly description: string;
  readonly inputSchema: Data;
  readonly outputSchema: Data | null;
  readonly handler: EffectSpec["handler"];
  readonly reconcile: EffectSpec["reconcile"] | null;
  definition(): Data;
  canonical(): string;
  digest(): string;
}

export function defineEffect(spec: EffectSpec): EffectDefinition {
  if (!spec.name.includes(":")) throw new Error(`an effect is named <namespace>:<operation>, not ${spec.name}`);
  if (!POLICIES.includes(spec.policy)) throw new Error(`policy is one of ${POLICIES.join(", ")} (what a repeat of the call means)`);
  const workspace = spec.workspace ?? "none";
  if (!WORKSPACE_ACCESS.includes(workspace)) throw new Error(`workspace is one of ${WORKSPACE_ACCESS.join(", ")}`);
  const full = {
    name: spec.name,
    version: spec.version ?? "0.1.0",
    policy: spec.policy,
    workspace,
    timeout: spec.timeout ?? 60,
    description: (spec.description ?? "").trim(),
    inputSchema: spec.inputSchema ?? { properties: {}, type: "object" },
    outputSchema: spec.outputSchema ?? null,
    handler: spec.handler,
    reconcile: spec.reconcile ?? null,
  };
  const definition = (): Data => ({
    kind: "effect", name: full.name, version: full.version, description: full.description,
    input_schema: full.inputSchema, output_schema: full.outputSchema, policy: full.policy,
    reconcile: full.reconcile !== null, timeout: full.timeout, workspace: full.workspace,
  });
  return { ...full, definition, canonical: () => canonical(definition()), digest: () => `sha256:${digest(definition())}` };
}

// ---- the worker ------------------------------------------------------------------------------

/** The engine refused the worker (a protocol or registration problem). */
export class WorkerError extends Error {
  override name = "WorkerError";
}

export interface WorkerOptions {
  url: string;
  agents?: AgentDefinition[];
  effects?: EffectDefinition[];
  token?: string;
  /** Steps run at once (default 4). */
  steps?: number;
  /** Invocations run at once (default 16). */
  invocations?: number;
  workerId?: string;
  /** Publish the definitions with the session (default true). */
  publish?: boolean;
  /** Seconds a poll waits for tasks (default 20). */
  pollWait?: number;
  log?: (message: string) => void;
}

type Running = { run: string; agent?: string; invocation?: string; ep: number; credential: string };

/** Runs agent states and serves effects for an engine. It decides nothing: the engine validates
 * every transition and owns every state. */
export class Worker {
  readonly url: string;
  readonly agents = new Map<string, AgentDefinition>();
  readonly effects = new Map<string, EffectDefinition>();
  readonly token: string | undefined;
  readonly workerId: string;
  readonly steps: number;
  readonly invocations: number;
  readonly pollWait: number;
  readonly publish: boolean;
  session: string | null = null;
  heartbeat = 10;
  private readonly log: (message: string) => void;
  private running = new Map<string, Running>();
  private cancels = new Map<string, EffectContext>();
  private stopping = false;
  /** While stopping: when reports stop being retried (ms since the epoch). */
  private giveUpAt: number | null = null;
  private wakeStop: () => void = () => undefined;
  private stopped: Promise<void> = new Promise((r) => (this.wakeStop = r));
  private wakeBeat: () => void = () => undefined;
  private beatEnded: Promise<void> = new Promise((r) => (this.wakeBeat = r));
  private beatAbort = new AbortController();
  private beat: Promise<void> | null = null;
  private loops: Promise<void>[] = [];
  private jobs = new Set<Promise<void>>();
  private polls = new Set<AbortController>();
  private opening: Promise<void> | null = null;
  private stopTask: Promise<void> | null = null;

  constructor(options: WorkerOptions) {
    this.url = options.url.replace(/\/$/, "");
    for (const a of options.agents ?? []) this.agents.set(`${a.name}@${a.version}`, a);
    for (const e of options.effects ?? []) this.effects.set(`${e.name}@${e.version}`, e);
    this.token = options.token ?? process.env.ENTELIA_TOKEN ?? undefined;
    this.workerId = options.workerId ?? `${hostname()}-${process.pid}`;
    this.steps = options.steps ?? 4;
    this.invocations = options.invocations ?? 16;
    this.pollWait = options.pollWait ?? 20;
    this.publish = options.publish ?? true;
    this.log = options.log ?? ((m) => console.warn(`entelia worker: ${m}`));
  }

  /** Sleep, or less when `until` settles (by default: when the worker stops). */
  private pause(ms: number, until: Promise<unknown> = this.stopped): Promise<unknown> {
    let t: NodeJS.Timeout | undefined;
    return Promise.race([new Promise((r) => (t = setTimeout(r, ms))), until]).finally(() => clearTimeout(t));
  }

  /** POST with retries on network errors and 5xx (the same body: the engine answers a repeat
   * with its first answer). While stopping, retries go on until the grace deadline. */
  private async post(path: string, body: Data, options: { retry?: boolean; signal?: AbortSignal } = {}): Promise<[number, any]> {
    const retry = options.retry ?? true;
    let delay = 200;
    for (;;) {
      try {
        const res = await fetch(this.url + path, {
          method: "POST", signal: options.signal, body: JSON.stringify(body),
          headers: { "content-type": "application/json", ...(this.token ? { authorization: `Bearer ${this.token}` } : {}) },
        });
        const text = await res.text();
        if (res.status >= 500 && retry) throw new Error(`${res.status}: ${text.slice(0, 200)}`);
        let parsed: any = {};
        try {
          parsed = text ? JSON.parse(text) : {};
        } catch {
          parsed = { error: { code: "http", message: text.slice(0, 300) } }; // not the engine (a proxy's page)
        }
        return [res.status, parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : { items: parsed }];
      } catch (e: any) {
        if (!retry || options.signal?.aborted) throw e;
        if (this.giveUpAt !== null && Date.now() > this.giveUpAt) throw e;
        this.log(`the engine is unreachable (${e?.message ?? e}); retrying in ${delay / 1000}s`);
        const signal = options.signal;
        await new Promise<void>((r) => {
          const t = setTimeout(done, delay);
          function done() {
            clearTimeout(t);
            signal?.removeEventListener("abort", done);
            r();
          }
          signal?.addEventListener("abort", done, { once: true });
        });
        if (signal?.aborted) throw e;
        delay = Math.min(delay * 2, 10_000);
      }
    }
  }

  /** Open a session: publish the definitions, declare what this worker serves. */
  async start(): Promise<void> {
    const publish: Data[] = [];
    if (this.publish) {
      for (const a of this.agents.values()) publish.push(a.definition());
      for (const e of this.effects.values()) publish.push(e.definition());
    }
    const serves: Data[] = [];
    for (const a of this.agents.values()) serves.push({ kind: "agent", name: a.name, version: a.version, digest: a.digest() });
    for (const e of this.effects.values()) serves.push({ kind: "effect", name: e.name, version: e.version, digest: e.digest() });
    const body: Data = { protocol: [PROTOCOL], worker_id: this.workerId, language: "typescript", sdk: SDK, sdk_version: SDK_VERSION, publish, serves };
    if (this.session) body.resume = this.session;
    const [status, ans] = await this.post("/v3/sessions", body);
    if (status >= 400) throw new WorkerError(`the engine refused the worker: ${JSON.stringify(ans.error ?? ans)}`);
    if (ans.refused?.length) throw new WorkerError(`the engine refused to let this worker serve: ${JSON.stringify(ans.refused)}`);
    this.session = ans.session;
    this.heartbeat = Number(ans.heartbeat) || 10;
  }

  /** The engine forgot session `seen`: open a new one, once however many loops notice (a loop
   * that finds it already reopened does nothing). A failure is retried after a pause. */
  private async reopen(seen: string | null): Promise<void> {
    while (this.opening) await this.opening;
    if (this.session !== seen) return; // another loop reopened it already
    this.opening = (async () => {
      this.log(`the engine forgot session ${seen}; opening a new one`);
      this.session = null;
      while (!this.stopping) {
        try {
          await this.start();
          return;
        } catch (e: any) {
          this.log(`cannot open a session: ${e?.message ?? e}; retrying in 5s`);
          await this.pause(5000);
        }
      }
    })().finally(() => (this.opening = null));
    await this.opening;
  }

  /** Start the loops in the background (after `start()`); `stop()` ends them. */
  serve(): void {
    this.beat = this.beatLoop();
    if (this.agents.size) this.loops.push(this.pollLoop(["step"], this.steps));
    if (this.effects.size) this.loops.push(this.pollLoop(["invoke", "reconcile"], this.invocations));
  }

  /** Serve until `stop()`, or until the process is stopped (SIGINT, SIGTERM). */
  async run(): Promise<void> {
    if (!this.session) await this.start();
    this.serve();
    const end = () => void this.stop();
    process.once("SIGINT", end);
    process.once("SIGTERM", end);
    try {
      await this.stopped;
      await this.stop();
    } finally {
      process.off("SIGINT", end);
      process.off("SIGTERM", end);
    }
  }

  /** Stop taking tasks; let running ones finish (up to `grace` seconds) while heartbeats keep
   * their leases and reports are still retried; then close the session. */
  stop(grace = 30): Promise<void> {
    this.stopTask ??= this.shutdown(grace);
    return this.stopTask;
  }

  private async shutdown(grace: number): Promise<void> {
    this.stopping = true;
    this.giveUpAt = Date.now() + grace * 1000;
    this.wakeStop();
    for (const c of this.polls) c.abort();
    await Promise.allSettled(this.loops);
    this.loops = [];
    if (this.jobs.size) {
      let t: NodeJS.Timeout | undefined;
      await Promise.race([Promise.allSettled([...this.jobs]), new Promise((r) => (t = setTimeout(r, grace * 1000)))]);
      clearTimeout(t);
    }
    // the heartbeats went on while the tasks finished; now they end
    this.wakeBeat();
    this.beatAbort.abort();
    if (this.beat) await this.beat.catch(() => undefined);
    this.beat = null;
    if (this.session) {
      await fetch(`${this.url}/v3/sessions/${this.session}`, {
        method: "DELETE", headers: this.token ? { authorization: `Bearer ${this.token}` } : {}, signal: AbortSignal.timeout(5000),
      }).catch(() => undefined);
      this.session = null;
    }
  }

  /** Apply a heartbeat's answer: flag cancellations, forget the leases the engine dropped (only
   * the dropped lease: a newer task under the same key, with another credential, is kept). */
  private applyBeat(ans: Data): void {
    for (const c of ans.cancel ?? []) {
      const ctx = this.cancels.get(c?.invocation ?? "");
      if (ctx) ctx.cancelRequested = true;
    }
    for (const d of ans.drop ?? []) {
      const key = `${d?.run}|${d?.agent ?? d?.invocation}`;
      const held = this.running.get(key);
      if (held && held.credential === d?.credential) this.running.delete(key);
    }
  }

  // heartbeats go on while stopping: running tasks keep their leases until they report
  private async beatLoop(): Promise<void> {
    for (;;) {
      await this.pause(this.heartbeat * 1000, this.beatEnded);
      if (this.beatAbort.signal.aborted) return;
      const session = this.session;
      try {
        const [status, ans] = await this.post(`/v3/sessions/${session}/beat`, { running: [...this.running.values()] }, { signal: this.beatAbort.signal });
        if (status === 404) await this.reopen(session);
        else this.applyBeat(ans);
      } catch (e: any) {
        if (this.beatAbort.signal.aborted) return;
        this.log(`heartbeat failed: ${e?.message ?? e}`);
      }
    }
  }

  private async pollLoop(kinds: string[], size: number): Promise<void> {
    let active = 0;
    let freed: () => void = () => undefined;
    while (!this.stopping) {
      if (active >= size) {
        await Promise.race([new Promise<void>((r) => (freed = r)), this.stopped]);
        continue;
      }
      const abort = new AbortController();
      this.polls.add(abort);
      const session = this.session;
      let tasks: Data[] = [];
      try {
        const [status, ans] = await this.post(`/v3/sessions/${session}/poll`,
          { operation: operation(), wait: this.pollWait, max: size - active, kinds }, { signal: abort.signal });
        if (status === 404) await this.reopen(session);
        else if (status >= 400) {
          this.log(`poll refused (${status}): ${JSON.stringify(ans.error ?? ans)}`);
          await this.pause(5000);
        } else tasks = Array.isArray(ans.tasks) ? ans.tasks : [];
      } catch (e: any) {
        // never let one poll end the loop
        if (this.stopping) return;
        this.log(`poll failed: ${e?.message ?? e}`);
        await this.pause(1000);
      } finally {
        this.polls.delete(abort);
      }
      for (const t of tasks) {
        active++;
        const job = this.handle(t).finally(() => {
          active--;
          this.jobs.delete(job);
          freed();
        });
        this.jobs.add(job);
      }
    }
  }

  private async handle(t: Data): Promise<void> {
    try {
      if (t.kind === "step") await this.step(t);
      else if (t.kind === "invoke") await this.invoke(t);
      else if (t.kind === "reconcile") await this.reconcileTask(t);
    } catch (e: any) {
      // never let one task kill the worker
      this.log(`task ${t?.kind} failed: ${e?.stack ?? e}`);
    }
  }

  // ---- steps ----
  /** The snapshot's values stored by reference (fetched before the handler runs: it does no I/O). */
  private async values(task: Data): Promise<Record<string, any>> {
    const out: Record<string, any> = {};
    for (const [pid, p] of Object.entries<Data>(task.snapshot?.promises ?? {})) {
      const v = p.value;
      if (v && typeof v === "object" && v.read) {
        const data = await getObject(v.read);
        out[pid] = data.length ? JSON.parse(data.toString("utf8")) : null;
      }
    }
    return out;
  }

  private async step(t: Data): Promise<void> {
    const key = `${t.run}|${t.agent}`;
    const mine: Running = { run: t.run, agent: t.agent, ep: t.ep, credential: t.credential };
    this.running.set(key, mine);
    try {
      let outcome: Data;
      try {
        // everything up to the outcome: any failure is the step's fault, reported
        const defn = `${t.definition?.name}@${t.definition?.version}`;
        const agent = this.agents.get(defn);
        if (!agent) throw new TransitionError(`this worker does not serve ${defn}`);
        const st = agent.states[t.state];
        if (!st) throw new TransitionError(`${defn} has no state ${t.state}`);
        const ctx = new Context(t, await this.values(t), agent);
        const out = await st.handler(ctx);
        if (!(out instanceof Transition)) {
          throw new TransitionError(`state ${t.state} returned ${String(out)}: return ctx.go(...), ctx.emit(...), ... or ctx.pending()`);
        }
        outcome = out.body;
        canonical(outcome); // data the engine cannot read is the handler's fault, not a request error
      } catch (e: any) {
        // the handler threw, or broke its declaration: a fault
        let message = `${e?.name ?? "Error"}: ${e?.message ?? e}`;
        if (!(e instanceof TransitionError) && e?.stack) message += `\n${String(e.stack).split("\n").slice(1, 4).join("\n")}`;
        outcome = { kind: "fault", message: message.slice(0, 4000) };
      }
      if (this.running.get(key) !== mine) return; // dropped by the engine while running
      const body = { agent: t.agent, step: t.step, ep: t.ep, credential: t.credential, outcome };
      const [status, ans] = await this.post(`/v3/runs/${encodeURIComponent(t.run)}/complete`, body);
      if (status >= 400) this.log(`complete ${t.run} ${t.agent} refused: ${JSON.stringify(ans.error)}`);
      else if (ans.receipt === "invalid") this.log(`the engine refused the transition of ${t.agent}: ${ans.reason}`);
    } finally {
      if (this.running.get(key) === mine) this.running.delete(key);
    }
  }

  // ---- effects ----
  private async invoke(t: Data): Promise<void> {
    const inv: string = t.invocation;
    const key = `${t.run}|${inv}`;
    const mine: Running = { run: t.run, invocation: inv, ep: t.ep, credential: t.credential };
    this.running.set(key, mine);
    const run = encodeURIComponent(t.run);
    const fail = (error: Data): Data => ({ invocation: inv, ep: t.ep, credential: t.credential, outcome: "fail", error });
    try {
      let body: Data | null = null;
      let value: unknown;
      let ran = false;
      try {
        const d = this.effects.get(`${t.effect}@${t.version}`);
        if (!d) throw new EffectError(`this worker does not serve ${t.effect}@${t.version}`, "unavailable");
        const ctx = new EffectContext({
          invocation: inv, effect: t.effect, version: t.version, key: t.key, run: t.run, attempt: t.ep, args: t.args ?? {},
          workspace: t.workspace ? new Workspace(t.workspace) : null,
          progress: (message, fraction) => void this.post(`/v3/runs/${run}/progress`,
            { invocation: inv, credential: t.credential, message, fraction }, { retry: false }).catch(() => undefined),
        });
        this.cancels.set(inv, ctx);
        value = await d.handler(t.args ?? {}, ctx);
        ran = true;
      } catch (e: any) {
        body = fail(e instanceof EffectError ? e.toJSON() : { class: "failed", message: `${e?.name ?? "Error"}: ${e?.message ?? e}` });
      }
      if (ran) {
        // the effect ran: its result must be stored before it is reported; if it cannot be,
        // nothing is reported (the lease expires, and the policy decides: retry or unknown),
        // never a failure for work that happened
        let data: string | null = null;
        try {
          data = canonical(value === undefined ? null : value);
        } catch (e: any) {
          body = fail({ class: "failed", message: `the result is not JSON: ${e?.message ?? e}` }); // the effect's own failure
        }
        if (data !== null) {
          for (let attempt = 0; attempt < 4; attempt++) {
            try {
              await putObject(t.result.grant, data);
              body = { invocation: inv, ep: t.ep, credential: t.credential, outcome: "ok", result: { ref: t.result.ref, sha256: sha256(data) } };
              break;
            } catch (e: any) {
              this.log(`cannot store the result of ${inv} (${e?.message ?? e}); retrying`);
              await new Promise((r) => setTimeout(r, 500 * 2 ** attempt));
            }
          }
        }
      }
      if (body === null) {
        this.log(`the result of ${inv} could not be stored; it is not reported`);
        return;
      }
      const [status, ans] = await this.post(`/v3/runs/${run}/report`, body);
      if (status >= 400) this.log(`report ${inv} refused: ${JSON.stringify(ans.error)}`);
    } finally {
      if (this.running.get(key) === mine) this.running.delete(key);
      this.cancels.delete(inv);
    }
  }

  private async reconcileTask(t: Data): Promise<void> {
    const d = this.effects.get(`${t.effect}@${t.version}`);
    if (!d?.reconcile) {
      this.log(`${t.effect} has no reconcile hook`);
      return;
    }
    const ctx = new EffectContext({ invocation: t.invocation, effect: t.effect, version: t.version, key: t.key, run: t.run, attempt: t.ep, args: t.args ?? {} });
    const out = await d.reconcile(ctx);
    let answer: Data;
    if (out instanceof Absent) answer = { absent: true };
    else if (out instanceof Applied && out.failed) answer = { applied: { outcome: "fail" } };
    else if (out instanceof Applied) {
      const data = canonical(out.result === undefined ? null : out.result);
      await putObject(t.result.grant, data);
      answer = { applied: { outcome: "ok", result: { ref: t.result.ref, sha256: sha256(data) } } };
    } else throw new TypeError(`a reconcile hook returns new Applied(...) or new Absent(), not ${String(out)}`);
    await this.post(`/v3/runs/${encodeURIComponent(t.run)}/reconciled`, { invocation: t.invocation, credential: t.credential, answer });
  }
}

// ---- the management API ----------------------------------------------------------------------

/** Statuses a run does not leave. */
export const ENDED = ["done", "failed", "ended"];

export class ApiError extends Error {
  override name = "ApiError";
  readonly status: number;
  readonly code: string;
  readonly details: unknown;
  constructor(status: number, code: string, message: string, details: unknown = null) {
    super(`${status} ${code}: ${message}`);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const q = (s: string) => encodeURIComponent(s);
const query = (params: Record<string, string | number | undefined | null>): string => {
  const kept = Object.entries(params).filter(([, v]) => v !== undefined && v !== null).map(([k, v]) => [k, String(v)]);
  return kept.length ? `?${new URLSearchParams(kept)}` : "";
};

/** The management API (`/api`): publish definitions, start runs, watch them, answer tasks.
 * Run statuses: running, stopped, attention (a fault, an unknown invocation or an open task),
 * and the ends done, failed, ended. */
export class Client {
  readonly url: string;
  readonly token: string | undefined;
  readonly timeout: number;
  constructor(url = "http://127.0.0.1:8080", options: { token?: string; timeout?: number } = {}) {
    this.url = url.replace(/\/$/, "");
    this.token = options.token ?? process.env.ENTELIA_TOKEN ?? undefined;
    this.timeout = options.timeout ?? 30;
  }

  async call(method: string, path: string, body?: unknown): Promise<any> {
    const res = await fetch(this.url + path, {
      method, signal: AbortSignal.timeout(this.timeout * 1000),
      headers: { "content-type": "application/json", ...(this.token ? { authorization: `Bearer ${this.token}` } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    if (res.status >= 400) {
      let err: Data = { message: text };
      try {
        const e = JSON.parse(text).error ?? {};
        err = e && typeof e === "object" ? e : { message: String(e) };
      } catch { /* not JSON */ }
      throw new ApiError(res.status, err.code ?? "error", err.message ?? "", err.details ?? null);
    }
    return res.status === 204 || !text ? null : JSON.parse(text);
  }

  // the engine
  health() {
    return this.call("GET", "/api/health");
  }
  capabilities() {
    return this.call("GET", "/api/capabilities");
  }
  workers() {
    return this.call("GET", "/api/workers");
  }

  // definitions
  publish(...definitions: Data[]) {
    return this.call("POST", "/api/definitions", { definitions });
  }
  compile(definition: Data) {
    return this.call("POST", "/api/compile", definition);
  }
  agents() {
    return this.call("GET", "/api/agents");
  }
  effects() {
    return this.call("GET", "/api/effects");
  }
  definition(kind: string, name: string, version: string) {
    return this.call("GET", `/api/definitions/${q(kind)}/${q(name)}/${q(version)}`);
  }

  // runs
  start(agent: string, input: Data = {}, options: { run?: string; version?: string; workspace?: string } = {}) {
    const body: Data = { agent, input };
    for (const k of ["run", "version", "workspace"] as const) if (options[k] !== undefined) body[k] = options[k];
    return this.call("POST", "/api/runs", body);
  }
  run(run: string) {
    return this.call("GET", `/api/runs/${q(run)}`);
  }
  runs(options: { status?: string; agent?: string; cursor?: string } = {}) {
    return this.call("GET", `/api/runs${query(options)}`);
  }
  promises(run: string, options: { agent?: string; label?: string } = {}) {
    return this.call("GET", `/api/runs/${q(run)}/promises${query(options)}`);
  }
  steps(run: string, cursor = 0, limit = 200) {
    return this.call("GET", `/api/runs/${q(run)}/steps${query({ cursor, limit })}`);
  }
  /** STOP, CONT, TERM, KILL, or USR with a message (to the agent's inbox). */
  signal(run: string, signal: string, options: { agent?: string; message?: unknown } = {}) {
    const body: Data = { signal, operation: operation() };
    if (options.agent) body.agent = options.agent;
    if (options.message !== undefined && options.message !== null) body.message = options.message;
    return this.call("POST", `/api/runs/${q(run)}/signals`, body);
  }
  /** A message to an agent's inbox (USR). */
  send(run: string, message: unknown, options: { agent?: string } = {}) {
    return this.signal(run, "USR", { agent: options.agent, message });
  }
  /** Resolve an invocation whose outcome is unknown: `ok` (with its value) or `fail`. */
  decide(run: string, invocation: string, outcome: "ok" | "fail", value?: unknown) {
    const body: Data = { invocation, outcome, operation: operation() };
    if (value !== undefined && value !== null) body.value = value;
    return this.call("POST", `/api/runs/${q(run)}/decide`, body);
  }
  /** Answer a `human:ask` task. */
  answer(run: string, invocation: string, answer: unknown) {
    return this.call("POST", `/api/runs/${q(run)}/answer`, { invocation, answer, operation: operation() });
  }
  invocations(options: { run?: string; status?: string } = {}) {
    return this.call("GET", `/api/invocations${query(options)}`);
  }
  tasks() {
    return this.call("GET", "/api/tasks");
  }
  events(since = 0, options: { run?: string; wait?: number } = {}) {
    return this.call("GET", `/api/events${query({ since, wait: options.wait ?? 0, run: options.run })}`);
  }
  object(ref: string) {
    return this.call("GET", `/api/objects${query({ ref })}`);
  }

  /** The run once it ends (or reaches a status in `stopOn`). */
  async wait(run: string, timeout = 300, stopOn: string[] = ["attention"]): Promise<Data> {
    const deadline = Date.now() + timeout * 1000;
    for (;;) {
      const row = await this.run(run);
      if (ENDED.includes(row.status) || stopOn.includes(row.status)) return row;
      if (Date.now() > deadline) throw new Error(`${run} is still ${row.status}`);
      await new Promise((r) => setTimeout(r, 100));
    }
  }
}
