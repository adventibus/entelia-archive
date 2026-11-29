// entelia's TypeScript SDK for protocol 2 (docs/protocol.md): agents and effects served by a
// worker for an engine. The engine owns every decision (which step runs, whether an effect is
// sent, what is journaled); a worker runs one state at a time and serves effects on its data
// plane, where agent workers call it with tokens the engine signed.
//
//   const measure = defineEffect({
//     name: "survey:measure", version: "1.0.0", policy: "read_only",
//     inputSchema: { type: "object", properties: { site: { type: "string" } }, required: ["site"] },
//     async handler({ site }) { return { site, score: 42 }; },
//   });
//   const inspect = defineAgent({
//     name: "survey:inspect", version: "1.0.0", requires: { "survey:measure": "^1" },
//     states: { async measure(ctx) { return done(await ctx.effect("survey:measure", { site: ctx.input.site })); } },
//   });
//   await new Worker({ url, agents: [inspect], effects: [measure] }).run();

import { createHash, createHmac, randomUUID, timingSafeEqual } from "node:crypto";
import { mkdir, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import { createServer, request as httpRequest, type IncomingMessage, type Server } from "node:http";
import { hostname, tmpdir } from "node:os";
import { dirname, join as joinPath, posix, relative, sep } from "node:path";

export const PROTOCOL = "2";
export const SDK = "entelia-typescript";
export const SDK_VERSION = "0.0.3";

export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Data = Record<string, any>;

// ---- canonical JSON, digests, tokens ---------------------------------------------------------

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
/** The digest of an effect's arguments. */
export const digest = (value: unknown): string => sha256(canonical(value));
export const operation = (): string => randomUUID().replaceAll("-", "");

export class TokenError extends Error {}

const unb64 = (text: string): Buffer => Buffer.from(text.replaceAll("-", "+").replaceAll("_", "/"), "base64");

/** The claims of an invocation token the engine signed with `key` (HMAC-SHA256). */
export function verifyToken(key: string, token: string, now = Date.now() / 1000): Data {
  const dot = token.indexOf(".");
  if (dot < 0) throw new TokenError("not a token");
  const body = token.slice(0, dot);
  const expected = createHmac("sha256", key).update(body).digest();
  const given = unb64(token.slice(dot + 1));
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) throw new TokenError("the token's signature does not hold");
  const claims = JSON.parse(unb64(body).toString("utf8"));
  if ((claims.exp ?? 0) < now) throw new TokenError("the token has expired");
  return claims;
}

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

// ---- what a state returns --------------------------------------------------------------------
export type Outcome =
  | { goto: string; spawns?: Record<string, { agent: string; input?: Data }> }
  | { finish: Json | undefined }
  | { wait: Data; then: string };

/** Run the named state next (a state may also return the name itself). */
export const next = (state: string): Outcome => ({ goto: state });
/** The agent is finished, with a result. */
export const done = (result: Json | undefined = null): Outcome => ({ finish: result ?? null });
/** Start children (`{name: {agent, input}}`), then run `then`. */
export const spawn = (children: Record<string, { agent: string; input?: Data }>, then: string): Outcome => ({ goto: then, spawns: children });
/** Wait for children; `onFault` decides their faults, `timeout` and `messages` may end the wait early. */
export const join = (children: string[], then: string, options: { onFault?: string; timeout?: number; messages?: boolean } = {}): Outcome => ({
  wait: { join: children, on_fault: options.onFault ?? null, timeout: options.timeout ?? null, messages: options.messages ?? false },
  then,
});
/** Ask a person; `name` names the question, `schema` constrains the answer. */
export const ask = (question: { name: string; question: string; schema?: Data; default?: Json; timeout?: number }, then: string): Outcome =>
  ({ wait: { answer: question }, then });
/** Sleep, then run `then`. */
export const sleep = (seconds: number, then: string): Outcome => ({ wait: { sleep: seconds }, then });

// ---- effects ---------------------------------------------------------------------------------
export type Policy = "read_only" | "idempotent" | "deduplicated" | "non_repeatable";

/** An effect failed; `kind` classifies it (failed, invalid, unavailable, refused, blocked, indeterminate). */
export class EffectError extends Error {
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

export interface EffectContext {
  invocation: string;
  effect: string;
  version: string;
  key: string;
  run: string;
  agent: string;
  policy: Data;
  workspace: Workspace | null;
  progress(message: string, fraction?: number): void;
}

export interface EffectSpec {
  name: string;
  version?: string;
  policy: Policy;
  workspace?: "none" | "read" | "write";
  timeout?: number;
  description?: string;
  inputSchema?: Data;
  outputSchema?: Data | null;
  handler(args: Data, ctx: EffectContext): Promise<unknown> | unknown;
}

export interface EffectDefinition extends Required<Omit<EffectSpec, "outputSchema">> {
  outputSchema: Data | null;
  definition(): Data;
}

export function defineEffect(spec: EffectSpec): EffectDefinition {
  if (!spec.name.includes(":")) throw new Error(`an effect is named <namespace>:<operation>, not ${spec.name}`);
  const full = {
    version: "0.1.0", workspace: "none" as const, timeout: 60, description: "", inputSchema: { type: "object" }, outputSchema: null,
    ...spec,
  };
  return {
    ...full,
    definition() {
      const declared = {
        kind: "effect", name: full.name, version: full.version, description: full.description,
        input_schema: full.inputSchema, output_schema: full.outputSchema,
        policy: { kind: full.policy, timeout: full.timeout }, workspace: full.workspace,
      };
      return { ...declared, digest: `sha256:${digest(declared)}` };
    },
  };
}

// ---- agents ----------------------------------------------------------------------------------
export type State = (ctx: Context, data: Data) => Promise<Outcome | string> | Outcome | string;

export interface AgentSpec {
  name: string;
  version?: string;
  start?: string;
  states: Record<string, State>;
  requires?: Record<string, string>;
  optional?: Record<string, string>;
  spawns?: string[];
  workspace?: "none" | "optional" | "read" | "write";
  inputSchema?: Data | null;
  description?: string;
}

export interface AgentDefinition extends Required<AgentSpec> {
  definition(): Data;
}

export function defineAgent(spec: AgentSpec): AgentDefinition {
  const names = Object.keys(spec.states);
  const start = spec.start ?? names[0];
  if (!names.includes(start)) throw new Error(`${spec.name}: start names no state: ${start}`);
  const full: Required<AgentSpec> = {
    version: "0.1.0", requires: {}, optional: {}, spawns: [], workspace: "optional", inputSchema: null, description: "",
    ...spec, start,
  };
  return {
    ...full,
    definition() {
      const declared = {
        kind: "agent", name: full.name, version: full.version, description: full.description,
        states: [start, ...names.filter((n) => n !== start)], start, requires: full.requires, optional: full.optional,
        spawns: full.spawns, workspace: full.workspace, input_schema: full.inputSchema,
      };
      return { ...declared, digest: `sha256:${digest(declared)}` };
    },
  };
}

export interface Artifact {
  kind: string;
  data: Buffer;
  agent: string;
  ref: string;
  sha256: string;
  summary: Data;
  json(): any;
}

/** The invocation was not sent and no other worker is reachable now. */
const AGAIN = Symbol("again");

/** What a running state sees: its task, and the calls it makes through the engine. */
export class Context {
  readonly input: Data;
  readonly state: string;
  readonly step: number;
  readonly runId: string;
  readonly agentId: string;
  readonly name: string | null;
  readonly woke: Data | null;
  readonly effects: Record<string, string>;
  readonly specs: Record<string, Data>;
  readonly workspace: Data | null;
  signals: [string, Json][] = [];
  notes: Data = {};
  signalsSeen = 0;
  private readonly box: Json[];
  private counts: Record<string, number> = {};

  private readonly worker: Worker;
  readonly task: Data;
  constructor(worker: Worker, task: Data) {
    this.worker = worker;
    this.task = task;
    this.input = task.input ?? {};
    this.state = task.state;
    this.step = task.step ?? 0;
    this.runId = task.run_id;
    this.agentId = task.agent_id;
    this.name = task.name ?? null;
    this.woke = task.wake && Object.keys(task.wake).length ? task.wake : null;
    this.effects = task.effects ?? {};
    this.specs = task.specs ?? {};
    this.workspace = task.workspace ?? null;
    this.box = task.mailbox ?? [];
  }

  /** Messages sent to this agent; reading them marks them seen when the step commits. */
  get mailbox(): Json[] {
    this.signalsSeen = this.box.length;
    return [...this.box];
  }

  /** Send a signal at commit: STOP, CONT, TERM, KILL, or a message. */
  signal(agentId: string, signal: string, message?: Json): void {
    this.signals.push([agentId, signal === "USR" || message !== undefined ? ["USR", message ?? null] : signal]);
  }

  note(key: string, value: Json): void {
    this.notes[key] = value;
  }

  private async attempt(method: string, path: string, body?: Data, query?: Data): Promise<any> {
    const qs = query ? `?${new URLSearchParams(query)}` : "";
    return this.worker.http(method, `/v2/attempts/${this.task.attempt_id}/${path}${qs}`, body, { "x-entelia-credential": this.task.credential });
  }

  /** Call an effect this agent requires. `key` names the request across steps; `call` names it in the state. */
  async effect(name: string, args: Data = {}, options: { key?: string; call?: string } = {}): Promise<any> {
    const body: Data = { effect: name, digest: digest(args) };
    if (options.key) body.key = options.key;
    else {
      let call = options.call;
      if (call === undefined) {
        this.counts[name] = (this.counts[name] ?? 0) + 1;
        call = `${name}#${this.counts[name]}`;
      }
      body.call_name = call;
    }
    const giveUp = Date.now() + this.worker.unavailableWait * 1000;
    let asked = 0;
    for (;;) {
      const decision = await this.attempt("POST", "invocations", { ...body, operation: operation() });
      switch (decision.decision) {
        case "recorded":
          return JSON.parse((await getObject(decision.read)).toString("utf8")).result;
        case "invoke": {
          let sent: any;
          try {
            sent = await this.send(decision, args);
          } catch (e) {
            if (e instanceof EffectError && e.kind === "indeterminate" && asked < 2) {
              asked++; // ask again: the journal decides by policy (resend or block)
              continue;
            }
            throw e;
          }
          if (sent !== AGAIN) return sent;
          if (Date.now() < giveUp) {
            await new Promise((r) => setTimeout(r, 250));
            continue;
          }
          throw new EffectError(`no reachable worker serves ${name}`, "unavailable");
        }
        case "pending":
          try {
            return await this.settled(decision.invocation_id);
          } catch (e) {
            if (e instanceof EffectError && e.kind === "indeterminate" && asked < 2) {
              asked++;
              continue;
            }
            throw e;
          }
        case "blocked":
          throw new EffectError(decision.reason ?? `${name} is blocked`, "blocked");
        case "unavailable":
          if (Date.now() < giveUp) {
            await new Promise((r) => setTimeout(r, 250));
            continue;
          }
      }
      throw new EffectError(decision.reason ?? `${name}: ${decision.decision}`, decision.decision ?? "refused");
    }
  }

  private async send(decision: Data, args: Data): Promise<any> {
    for (let i = 0; i < 8; i++) {
      const timeout = Math.max(1, decision.expires - Date.now() / 1000);
      let answer: { status: number; body: any };
      try {
        answer = await invoke(decision.connectivity, { token: decision.token, arguments: args }, timeout);
      } catch (e: any) {
        if (e?.unreachable) {
          decision = await this.attempt("POST", `invocations/${decision.invocation_id}/unreachable`, {});
          if (decision.decision !== "invoke") return AGAIN; // no other worker now: ask again
          continue;
        }
        return this.settled(decision.invocation_id);
      }
      return this.settled(decision.invocation_id, answer);
    }
    throw new EffectError("no effect worker could be reached", "unavailable");
  }

  private async settled(id: string, answer?: { status: number; body: any }): Promise<any> {
    for (;;) {
      const status = await this.worker.http("GET", `/v2/invocations/${id}`);
      if (status.status === "completed") {
        if (answer?.status === 200 && answer.body?.sha256 === status.sha256) return answer.body.result;
        return JSON.parse((await getObject(status.read)).toString("utf8")).result;
      }
      if (status.status === "failed") {
        const e = status.error ?? {};
        throw new EffectError(e.message ?? "the effect failed", e.class ?? "failed", e.details ?? null);
      }
      if (status.status === "indeterminate") throw new EffectError(`invocation ${id} has an unknown outcome`, "indeterminate");
      if (answer && [400, 403, 404].includes(answer.status)) {
        const e = answer.body?.error ?? {};
        throw new EffectError(e.message ?? "refused", e.class ?? "refused");
      }
      await new Promise((r) => setTimeout(r, 100));
    }
  }

  /** Publish an artifact (JSON, or bytes) at commit; returns its reference. */
  async publish(kind: string, payload: unknown, summary: Data = {}): Promise<string> {
    const data = payload instanceof Uint8Array ? payload : Buffer.from(canonical(payload));
    const sha = sha256(data);
    const where = await this.attempt("POST", "artifacts", { operation: operation(), kind, sha256: sha });
    await putObject(where.write, data);
    await this.attempt("POST", "artifacts", { operation: operation(), kind, ref: where.ref, sha256: sha, summary });
    return where.ref;
  }

  /** An artifact published in this run (`by` a child's name or agent id when several did). */
  async read(kind: string, by?: string): Promise<Artifact> {
    const found = await this.attempt("GET", `artifacts/${encodeURIComponent(kind)}`, undefined, by ? { by } : undefined);
    const data = await getObject(found.read);
    return { kind, data, agent: found.agent, ref: found.ref, sha256: found.sha256 ?? "", summary: found.summary ?? {}, json: () => JSON.parse(data.toString("utf8")) };
  }

  /** This agent's children: name, id, status, view, result. */
  async children(): Promise<Data[]> {
    return this.attempt("GET", "children");
  }
}

// ---- the data plane --------------------------------------------------------------------------
function invoke(connectivity: Data, body: Data, timeout: number): Promise<{ status: number; body: any }> {
  const payload = JSON.stringify(body);
  const target = connectivity.kind === "ipc" ? { socketPath: connectivity.path, path: "/invoke" } : (() => {
    const u = new URL(`${String(connectivity.url).replace(/\/$/, "")}/invoke`);
    return { hostname: u.hostname, port: u.port, path: u.pathname };
  })();
  return new Promise((resolve, reject) => {
    let sent = false;
    const req = httpRequest({ ...target, method: "POST", headers: { "content-type": "application/json", "content-length": Buffer.byteLength(payload) }, timeout: timeout * 1000 }, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        let parsed: any = null;
        try { parsed = JSON.parse(text); } catch { /* not JSON */ }
        resolve({ status: res.statusCode ?? 0, body: parsed });
      });
    });
    req.on("socket", (s) => s.on("connect", () => (sent = true)));
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", (e: any) => {
      if (!sent && ["ECONNREFUSED", "ENOENT", "EHOSTUNREACH", "ENOTFOUND"].includes(e.code)) e.unreachable = true;
      reject(e);
    });
    req.end(payload);
  });
}

function readBody(req: IncomingMessage): Promise<Data> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      try { resolve(chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {}); } catch (e) { reject(e); }
    });
    req.on("error", reject);
  });
}

function missing(schema: Data, args: Data): string | null {
  for (const key of schema?.required ?? []) if (!(key in args)) return `'${key}' is required`;
  return null;
}

// ---- the worker ------------------------------------------------------------------------------
export interface WorkerOptions {
  url: string;
  agents?: AgentDefinition[];
  effects?: EffectDefinition[];
  token?: string;
  workerId?: string;
  concurrency?: number;
  /** Data-plane address: "host:port" (default 127.0.0.1:0). */
  listen?: string;
  advertise?: string;
  /** Serve effects on a Unix socket (true: a temporary path). */
  ipc?: boolean | string;
  pollWait?: number;
  unavailableWait?: number;
}

export class Worker {
  readonly url: string;
  readonly agents = new Map<string, AgentDefinition>();
  readonly effects = new Map<string, EffectDefinition>();
  readonly token: string | undefined;
  readonly workerId: string;
  readonly unavailableWait: number;
  session: string | null = null;
  heartbeat = 5;
  steps = 0;
  private invocationKey = "";
  private connectivity: Data | null = null;
  private server: Server | null = null;
  private running = false;
  private loops: Promise<void>[] = [];
  private polls = new Set<AbortController>();
  private inflight = new Map<string, Promise<[number, Data]>>();
  private wake: () => void = () => undefined;
  private stopping: Promise<void> = new Promise((r) => (this.wake = r));
  /** Sleep, or less when the worker stops. */
  private pause(ms: number): Promise<unknown> {
    let timer: NodeJS.Timeout | undefined;
    return Promise.race([new Promise((r) => (timer = setTimeout(r, ms))), this.stopping]).finally(() => clearTimeout(timer));
  }

  private readonly options: WorkerOptions;
  constructor(options: WorkerOptions) {
    this.options = options;
    this.url = options.url.replace(/\/$/, "");
    for (const a of options.agents ?? []) this.agents.set(`${a.name}@${a.version}`, a);
    for (const e of options.effects ?? []) this.effects.set(`${e.name}@${e.version}`, e);
    this.token = options.token ?? process.env.ENTELIA_TOKEN ?? undefined;
    this.workerId = options.workerId ?? `${hostname()}-${process.pid}-${operation().slice(0, 4)}`;
    this.unavailableWait = options.unavailableWait ?? 10;
  }

  /** A request to the engine; throws on an error answer (with `status`). */
  async http(method: string, path: string, body?: Data, headers: Record<string, string> = {}, signal?: AbortSignal): Promise<any> {
    const res = await fetch(this.url + path, {
      method, signal,
      headers: { "content-type": "application/json", ...(this.token ? { authorization: `Bearer ${this.token}` } : {}), ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) throw Object.assign(new Error(`${method} ${path}: ${res.status} ${text}`), { status: res.status });
    if (res.status === 204 || !text) return null;
    return JSON.parse(text);
  }

  definitions(): Data {
    return { agents: [...this.agents.values()].map((a) => a.definition()), effects: [...this.effects.values()].map((e) => e.definition()) };
  }

  async start(): Promise<void> {
    if (this.effects.size) await this.serveEffects();
    await this.openSession();
    this.running = true;
    this.loops.push(this.beatLoop());
    if (this.agents.size) for (let i = 0; i < (this.options.concurrency ?? 4); i++) this.loops.push(this.pollLoop());
  }

  async stop(): Promise<void> {
    this.running = false;
    this.wake();
    for (const c of this.polls) c.abort();
    await Promise.allSettled(this.loops);
    this.loops = [];
    if (this.session) await this.http("DELETE", `/v2/sessions/${this.session}`).catch(() => undefined);
    if (this.server) await new Promise((r) => this.server!.close(() => r(null)));
    this.server = null;
  }

  /** Serve until the process is stopped (SIGINT, SIGTERM). */
  async run(): Promise<void> {
    await this.start();
    await new Promise<void>((resolve) => {
      const end = () => resolve();
      process.once("SIGINT", end);
      process.once("SIGTERM", end);
    });
    await this.stop();
  }

  private async openSession(): Promise<void> {
    const hello = await this.http("POST", "/v2/sessions", {
      worker_id: this.workerId, language: "typescript", sdk: SDK, sdk_version: SDK_VERSION, protocol: [PROTOCOL],
      host: hostname(), connectivity: this.connectivity, ...this.definitions(),
    });
    if (hello.refused?.length) throw new Error(`the engine refused definitions: ${JSON.stringify(hello.refused)}`);
    this.session = hello.session_id;
    this.invocationKey = hello.invocation_key ?? "";
    this.heartbeat = hello.heartbeat ?? 5;
  }

  private async beatLoop(): Promise<void> {
    while (this.running) {
      await this.pause(this.heartbeat * 1000);
      if (!this.running) return;
      try {
        await this.http("POST", `/v2/sessions/${this.session}/beat`);
      } catch (e: any) {
        if (e.status === 404) await this.openSession().catch(() => undefined);
      }
    }
  }

  private async pollLoop(): Promise<void> {
    while (this.running) {
      const abort = new AbortController();
      this.polls.add(abort);
      try {
        const task = await this.http("POST", `/v2/sessions/${this.session}/poll`, { operation: operation(), wait: this.options.pollWait ?? 20 }, {}, abort.signal);
        if (task) await this.runTask(task);
      } catch (e: any) {
        if (!this.running) return;
        await this.pause(500);
      } finally {
        this.polls.delete(abort);
      }
    }
  }

  async runTask(task: Data): Promise<void> {
    const agent = this.agents.get(`${task.type}@${task.version}`);
    const ctx = new Context(this, task);
    const data: Data = structuredClone(task.data ?? {});
    let outcome: Data;
    let spawns: Data = {};
    if (!agent) outcome = { fault: `this worker has no ${task.type} ${task.version}` };
    else {
      const state = agent.states[task.state];
      try {
        if (!state) throw new Error(`${agent.name} has no state ${task.state}`);
        let result: any = await state(ctx, data);
        if (typeof result === "string") result = next(result);
        if (result && "goto" in result) {
          if (!(result.goto in agent.states)) throw new Error(`${agent.name}: the next state names no state: ${result.goto}`);
          spawns = result.spawns ?? {};
          outcome = { goto: result.goto };
        } else if (result && "finish" in result) outcome = { finish: result.finish ?? null };
        else if (result && "wait" in result) outcome = { wait: result.wait, then: result.then };
        else throw new Error(`${agent.name}: a state returned ${JSON.stringify(result)}`);
      } catch (e: any) {
        outcome = { fault: `${e?.name ?? "Error"}: ${e?.message ?? e}`.slice(0, 2000) };
      }
    }
    const body = { operation: operation(), data, outcome, spawns, signals: ctx.signals, signals_seen: ctx.signalsSeen, notes: ctx.notes };
    for (let i = 0; i < 5; i++) {
      try {
        await this.http("POST", `/v2/attempts/${task.attempt_id}/complete`, body, { "x-entelia-credential": task.credential });
        this.steps++;
        return;
      } catch (e: any) {
        if (e.status) return; // the engine answered: the attempt is gone (lease lost)
        await new Promise((r) => setTimeout(r, 200 * (i + 1)));
      }
    }
  }

  // ---- effects ---------------------------------------------------------------------------
  private async serveEffects(): Promise<void> {
    const server = createServer(async (req, res) => {
      let status = 404;
      let answer: Data = { error: { class: "invalid", message: `no route ${req.method} ${req.url}` } };
      try {
        if (req.method === "POST" && req.url?.replace(/\/$/, "") === "/invoke") [status, answer] = await this.handle(await readBody(req));
      } catch (e: any) {
        [status, answer] = [500, { error: { class: "failed", message: String(e?.message ?? e) } }];
      }
      const text = JSON.stringify(answer);
      res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(text) });
      res.end(text);
    });
    this.server = server;
    if (this.options.ipc) {
      const path = typeof this.options.ipc === "string" ? this.options.ipc : joinPath(tmpdir(), `entelia-${operation().slice(0, 8)}.sock`);
      await rm(path, { force: true });
      await new Promise<void>((r) => server.listen(path, () => r()));
      this.connectivity = { kind: "ipc", path, host: hostname() };
      return;
    }
    const at = (this.options.listen ?? "127.0.0.1:0").lastIndexOf(":");
    const host = (this.options.listen ?? "127.0.0.1:0").slice(0, at) || "127.0.0.1";
    const port = Number((this.options.listen ?? "127.0.0.1:0").slice(at + 1) || 0);
    await new Promise<void>((r) => server.listen(port, host, () => r()));
    const bound = (server.address() as { port: number }).port;
    this.connectivity = { kind: "http", url: this.options.advertise ?? `http://${host}:${bound}` };
  }

  private async handle(body: Data): Promise<[number, Data]> {
    let claims: Data;
    try {
      claims = verifyToken(this.invocationKey, String(body.token ?? ""));
    } catch (e: any) {
      return [403, { error: { class: "refused", message: e.message } }];
    }
    const args: Data = body.arguments ?? {};
    if (claims.digest !== digest(args)) return [403, { error: { class: "refused", message: "the arguments are not the ones authorized" } }];
    const effect = this.effects.get(`${claims.effect}@${claims.version}`);
    if (!effect) return [404, { error: { class: "refused", message: `${claims.effect} ${claims.version} is not served here` } }];
    let running = this.inflight.get(claims.inv);
    if (!running) {
      running = this.carryOut(effect, claims, args).finally(() => this.inflight.delete(claims.inv));
      this.inflight.set(claims.inv, running);
    }
    return running;
  }

  private async carryOut(effect: EffectDefinition, claims: Data, args: Data): Promise<[number, Data]> {
    const inv = claims.inv;
    const invalid = missing(effect.inputSchema, args);
    if (invalid) {
      const error = { class: "invalid", message: invalid };
      await this.report(inv, { outcome: "failed", error });
      return [422, { error }];
    }
    const ctx: EffectContext = {
      invocation: inv, effect: effect.name, version: effect.version, key: claims.key ?? "", run: claims.run ?? "", agent: claims.agent ?? "",
      policy: claims.policy ?? {}, workspace: claims.grant ? new Workspace(claims.grant) : null,
      progress: (message, fraction) => void this.http("POST", `/v2/invocations/${inv}/progress`, { operation: operation(), message, fraction: fraction ?? null }).catch(() => undefined),
    };
    let result: unknown;
    try {
      let timer: NodeJS.Timeout | undefined;
      const timeout = new Promise((_, reject) => (timer = setTimeout(() => reject(Object.assign(new Error(`${effect.name} took longer than ${effect.timeout}s`), { timedOut: true })), effect.timeout * 1000)));
      try {
        result = await Promise.race([Promise.resolve(effect.handler(args, ctx)), timeout]);
      } finally {
        clearTimeout(timer);
      }
    } catch (e: any) {
      const error = e instanceof EffectError ? e.toJSON() : { class: e?.timedOut ? "timeout" : "failed", message: String(e?.message ?? e) };
      const outcome = e?.timedOut || (e instanceof EffectError && e.kind === "indeterminate") ? "unknown" : "failed";
      await this.report(inv, { outcome, error });
      return [e?.timedOut ? 504 : 422, { error }];
    }
    const data = JSON.stringify({ result: result ?? null });
    try {
      await putObject(claims.result, data);
    } catch (e: any) {
      const error = { class: "indeterminate", message: `the result could not be stored: ${e?.message ?? e}` };
      await this.report(inv, { outcome: "unknown", error });
      return [503, { error }];
    }
    const sha = sha256(data);
    const reference = `results/${claims.run}/${inv}.json`;
    if (!(await this.report(inv, { outcome: "completed", result_ref: reference, sha256: sha }))) {
      return [503, { error: { class: "indeterminate", message: "the engine did not take the report" } }];
    }
    return [200, { result: result ?? null, result_ref: reference, sha256: sha }];
  }

  private async report(inv: string, body: Data): Promise<boolean> {
    const deadline = Date.now() + 30_000;
    for (;;) {
      try {
        await this.http("POST", `/v2/invocations/${inv}/report`, { operation: operation(), ...body }, { "x-entelia-session": this.session ?? "" });
        return true;
      } catch (e: any) {
        if (e.status || Date.now() > deadline) return false;
        await new Promise((r) => setTimeout(r, 500));
      }
    }
  }
}

// ---- the management API ----------------------------------------------------------------------
export class Client {
  readonly url: string;
  readonly token: string | undefined;
  constructor(url = "http://127.0.0.1:8080", token: string | undefined = process.env.ENTELIA_TOKEN) {
    this.url = url.replace(/\/$/, "");
    this.token = token;
  }
  async call(method: string, path: string, body?: Data): Promise<any> {
    const res = await fetch(this.url + path, {
      method, headers: { "content-type": "application/json", ...(this.token ? { authorization: `Bearer ${this.token}` } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    if (!res.ok) throw Object.assign(new Error(`${res.status}: ${text}`), { status: res.status });
    return text ? JSON.parse(text) : null;
  }
  start(agent: string, input: Data = {}, options: { run?: string; version?: string } = {}) {
    return this.call("POST", "/api/runs", { agent, input, ...options });
  }
  run(id: string) {
    return this.call("GET", `/api/runs/${encodeURIComponent(id)}`);
  }
  questions(run?: string) {
    return this.call("GET", `/api/questions${run ? `?run=${encodeURIComponent(run)}` : ""}`);
  }
  answer(questionId: string, answer: Json) {
    return this.call("POST", `/api/questions/${questionId}/answer`, { answer });
  }
  signal(run: string, signal: string, options: { message?: Json; agent?: string } = {}) {
    return this.call("POST", `/api/runs/${encodeURIComponent(run)}/signals`, { signal, ...options });
  }
  /** The run once it ends, or once it waits on a person or an operator. */
  async wait(id: string, timeout = 300, stopOn = ["fault", "answer"]): Promise<Data> {
    const deadline = Date.now() + timeout * 1000;
    for (;;) {
      const row = await this.run(id);
      const kinds = new Set<string>([row, ...(row.tree ?? [])].flatMap((r: Data) => (r.reasons ?? []).map((x: Data) => x.kind)));
      if (["succeeded", "terminated"].includes(row.status) || stopOn.some((k) => kinds.has(k))) return row;
      if (Date.now() > deadline) throw new Error(`${id} is still ${row.view}`);
      await new Promise((r) => setTimeout(r, 100));
    }
  }
}
