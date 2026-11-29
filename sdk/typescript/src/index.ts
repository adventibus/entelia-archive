// entelia's TypeScript SDK: agents and tools served by a worker for an engine, over the
// execution protocol (docs/protocol.md). The engine decides everything durable: transitions,
// leases, which effects run, what is journaled. A worker runs one state's code and reports what
// it asked for: the next state, a spawn, a wait, the end, or a fault.
//
//   const inspect = defineAgent({
//     name: "inspect", version: "1.0.0", tools: ["survey.measure"], writes: ["finding"],
//     states: {
//       async measure(ctx, data) {
//         const found = await ctx.call("survey.measure", { site: ctx.input.site });
//         await ctx.write("finding", found);
//         return done();
//       },
//     },
//   });
//   await new Worker({ url, agents: [inspect], tools: [measure] }).run();

import { createHash, randomUUID } from "node:crypto";

export const PROTOCOL = "1";
export const SDK = "entelia-typescript";
export const SDK_VERSION = "0.0.3";
const CREDENTIAL = "X-Entelia-Credential";

export type Json = null | boolean | number | string | Json[] | { [key: string]: Json };
export type Data = Record<string, any>;

// ---- what a state returns --------------------------------------------------------------------
export type Outcome =
  | { kind: "state"; state: string }
  | { kind: "done" }
  | { kind: "spawn"; children: Record<string, { agent: string; input?: Data }>; then: string }
  | { kind: "wait"; wait: Data; then: string };

/** Run the named state next. */
export const next = (state: string): Outcome => ({ kind: "state", state });
/** The agent is finished. */
export const done = (): Outcome => ({ kind: "done" });
/** Start children, then run `then`. */
export const spawn = (
  children: Record<string, { agent: string; input?: Data }>,
  then: string,
): Outcome => ({ kind: "spawn", children, then });
/** Wait for children to end (`onFault`: the state that decides their faults). */
export const join = (children: string[], then: string, onFault?: string): Outcome => ({
  kind: "wait",
  wait: { kind: "join", children, on_fault: onFault ?? null, timeout: null, messages: false },
  then,
});
/** Ask a person; `question.name` names it, `schema` constrains the answer. */
export const ask = (
  question: { name: string; question: string; schema?: Data; default?: Json },
  then: string,
): Outcome => ({ kind: "wait", wait: { kind: "answer", ...question }, then });
/** Sleep, then run `then`. */
export const sleep = (seconds: number, then: string): Outcome => ({
  kind: "wait",
  wait: { kind: "sleep", seconds },
  then,
});

// ---- declarations ----------------------------------------------------------------------------
export type State = (ctx: Context, data: Data) => Promise<Outcome | string>;

export interface AgentSpec {
  name: string;
  version?: string;
  start?: string;
  states: Record<string, State>;
  tools?: string[];
  spawns?: string[];
  reads?: string[] | null;
  writes?: string[] | null;
  input?: Data | null;
  description?: string;
}

export interface ToolSpec {
  name: string;
  policy: "read_only" | "idempotent" | "deduplicated" | "non_repeatable" | Data;
  description?: string;
  inputSchema?: Data;
  outputSchema?: Data | null;
  version?: string;
  handler: (args: Data, call: { key: string | null; attempt: number }) => Promise<Json>;
}

export interface Agent extends AgentSpec {
  declaration(): Data;
}

export function defineAgent(spec: AgentSpec): Agent {
  const names = Object.keys(spec.states);
  if (names.length === 0) throw new Error(`agent ${spec.name} declares no states`);
  const start = spec.start ?? names[0];
  if (!names.includes(start)) throw new Error(`agent ${spec.name}: no state ${start}`);
  return {
    ...spec,
    declaration() {
      const body: Data = {
        type: spec.name,
        version: spec.version ?? "0",
        states: [start, ...names.filter((n) => n !== start)],
        start,
        tools: spec.tools ?? [],
        spawns: spec.spawns ?? [],
        reads: spec.reads ?? null,
        writes: spec.writes ?? null,
        input: spec.input ?? null,
        attach: "none",
        description: spec.description ?? "",
      };
      const digest = createHash("sha256");
      for (const name of names) digest.update(name).update(spec.states[name].toString());
      digest.update(JSON.stringify(body));
      body.digest = "sha256:" + digest.digest("hex").slice(0, 32);
      return body;
    },
  };
}

export const defineTool = (spec: ToolSpec): ToolSpec => spec;

/** A failure of an effect, as the engine classifies it (`transient`, `refused`, ...). */
export class EffectError extends Error {
  readonly cls: string;
  readonly code: string | null;
  constructor(cls: string, message: string, code: string | null = null) {
    super(`${cls}: ${message}`);
    this.cls = cls;
    this.code = code;
  }
}

// ---- the context a state gets ----------------------------------------------------------------
class Http {
  readonly url: string;
  readonly headers: Record<string, string>;
  constructor(url: string, token?: string) {
    this.url = url.replace(/\/$/, "");
    this.headers = { "content-type": "application/json" };
    if (token) this.headers.authorization = `Bearer ${token}`;
  }
  async request(
    method: string,
    path: string,
    body?: unknown,
    headers: Record<string, string> = {},
  ): Promise<Response> {
    let last: unknown;
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        return await fetch(this.url + path, {
          method,
          headers: { ...this.headers, ...headers },
          body: body === undefined ? undefined : JSON.stringify(body),
        });
      } catch (error) {
        last = error; // the same body again: operation ids make a repeat safe
        await new Promise((r) => setTimeout(r, Math.min(200 * 2 ** attempt, 2000)));
      }
    }
    throw new Error(`the engine did not answer ${method} ${path}: ${String(last)}`);
  }
  async json(method: string, path: string, body?: unknown, headers?: Record<string, string>) {
    const response = await this.request(method, path, body, headers);
    const text = await response.text();
    if (response.status >= 400) throw new Error(`${method} ${path}: ${response.status} ${text}`);
    return text ? JSON.parse(text) : null;
  }
}

const op = () => randomUUID().replaceAll("-", "");

export interface Files {
  read(path: string): Promise<Buffer>;
  readText(path: string): Promise<string>;
  write(path: string, data: string | Buffer): Promise<void>;
  create(path: string, data: string | Buffer): Promise<boolean>;
  exists(path: string): Promise<boolean>;
  list(prefix: string): Promise<string[]>;
}

export class Context {
  readonly id: string;
  readonly name: string;
  readonly step: number;
  readonly state: string;
  readonly input: Data;
  readonly parameters: Data;
  readonly woke: Data;
  readonly children: Record<string, string>;
  readonly files: Files;
  readonly signalsSent: [string, Json][] = [];
  readonly notes: Data = {};
  signalsSeen = 0;
  private readonly task: Data;
  private readonly http: Http;
  private readonly worker: Worker;
  private readonly path: string;
  private readonly credential: Record<string, string>;

  constructor(worker: Worker, http: Http, task: Data) {
    this.worker = worker;
    this.http = http;
    this.task = task;
    this.id = task.agent_id;
    this.name = task.name ?? task.agent_id;
    this.step = task.step;
    this.state = task.state;
    this.input = task.input ?? {};
    this.parameters = task.parameters ?? {};
    this.woke = task.wake ?? {};
    this.children = task.children ?? {};
    this.path = `/v1/attempts/${task.attempt_id}`;
    this.credential = { [CREDENTIAL]: task.credential };
    this.files = this.makeFiles();
  }

  /** USR messages sent to this agent; reading them consumes them when the state commits. */
  get signals(): Json[] {
    this.signalsSeen = (this.task.mailbox ?? []).length;
    return this.task.mailbox ?? [];
  }

  /** A key stable across the retries of this state (for idempotency keys). */
  effectKey(name: string): string {
    return `${this.task.key_prefix}/${name}`;
  }

  private post(what: string, body: Data) {
    return this.http.json("POST", `${this.path}/${what}`, body, this.credential);
  }

  /** Call a tool the agent may call; the engine decides whether it runs. */
  async call(
    effect: string,
    args: Data = {},
    options: { callName?: string; idempotencyKey?: string } = {},
  ): Promise<any> {
    let answer = await this.post("effects", {
      operation: op(),
      effect,
      arguments: args,
      call_name: options.callName ?? null,
      idempotency_key: options.idempotencyKey ?? null,
    });
    while (answer.execute) {
      const execution = answer.execute;
      const report = await this.worker.execute(execution);
      answer = await this.post(`effects/${answer.intent}/report`, {
        operation: op(),
        execution: execution.execution,
        ...report,
      });
    }
    if (answer.error) {
      throw new EffectError(answer.error.class ?? "failed", answer.error.message ?? "", answer.error.code ?? null);
    }
    return answer.result;
  }

  /** Publish an artifact: staged now, visible when this step commits. */
  async write(artifactType: string, payload: Data, envelope: Data = {}): Promise<string> {
    const answer = await this.post("artifacts", {
      operation: op(),
      artifact_type: artifactType,
      payload,
      ...envelope,
    });
    return answer.path;
  }

  /** Read a published artifact (`by`: the publishing agent's name). */
  async read(artifactType: string, by?: string): Promise<Data> {
    const query = by ? `?by=${encodeURIComponent(by)}` : "";
    const response = await this.http.request(
      "GET",
      `${this.path}/artifacts/${artifactType}${query}`,
      undefined,
      this.credential,
    );
    const body = await response.json();
    if (response.status === 404) throw new Error(body.error ?? `no ${artifactType}`);
    if (response.status >= 400) throw new Error(body.error ?? String(response.status));
    return body;
  }

  async has(artifactType: string, by?: string): Promise<boolean> {
    const query = by ? `?has=1&by=${encodeURIComponent(by)}` : "?has=1";
    const response = await this.http.request(
      "GET",
      `${this.path}/artifacts/${artifactType}${query}`,
      undefined,
      this.credential,
    );
    return Boolean((await response.json()).has);
  }

  /** Signal another agent after this step commits (`STOP`, `CONT`, `TERM`, `KILL`). */
  signal(target: string, signal: Json): void {
    this.signalsSent.push([target, signal]);
  }

  note(entry: Data): void {
    Object.assign(this.notes, entry);
  }

  private makeFiles(): Files {
    const call = async (body: Data) => {
      const response = await this.http.request("POST", `${this.path}/files`, body, this.credential);
      const answer = await response.json();
      if (response.status === 404) throw Object.assign(new Error(`no file ${body.path}`), { code: "ENOENT" });
      if (response.status >= 400) throw new Error(answer.error ?? String(response.status));
      return answer;
    };
    const b64 = (data: string | Buffer) => Buffer.from(data).toString("base64");
    return {
      read: async (path) => Buffer.from((await call({ op: "read", path })).data, "base64"),
      readText: async (path) => Buffer.from((await call({ op: "read", path })).data, "base64").toString(),
      write: async (path, data) => void (await call({ op: "write", path, data: b64(data) })),
      create: async (path, data) => Boolean((await call({ op: "create", path, data: b64(data) })).created),
      exists: async (path) => Boolean((await call({ op: "exists", path })).exists),
      list: async (prefix) => (await call({ op: "list", prefix })).paths,
    };
  }
}

// ---- the worker ------------------------------------------------------------------------------
export interface WorkerOptions {
  url: string;
  agents: Agent[];
  tools?: ToolSpec[];
  token?: string;
  workerId?: string;
  concurrency?: number;
}

export class Worker {
  readonly agents: Map<string, Agent>;
  readonly tools: Map<string, ToolSpec>;
  readonly workerId: string;
  readonly concurrency: number;
  session: string | null = null;
  heartbeat = 5;
  ran = 0;
  private readonly http: Http;
  private stopping = false;

  constructor(options: WorkerOptions) {
    this.http = new Http(options.url, options.token ?? process.env.ENTELIA_TOKEN);
    this.agents = new Map(options.agents.map((a) => [a.name, a]));
    this.tools = new Map((options.tools ?? []).map((t) => [t.name, t]));
    this.workerId = options.workerId ?? `ts-${randomUUID().slice(0, 8)}`;
    this.concurrency = options.concurrency ?? 4;
  }

  helloBody(): Data {
    return {
      worker_id: this.workerId,
      language: "typescript",
      sdk: SDK,
      sdk_version: SDK_VERSION,
      protocol: [PROTOCOL],
      serves: [...this.agents.values()].map((a) => a.declaration()),
      tools: [...this.tools.values()].map((t) => ({
        name: t.name,
        description: t.description ?? "",
        input_schema: t.inputSchema ?? { type: "object" },
        output_schema: t.outputSchema ?? null,
        policy: typeof t.policy === "string" ? { kind: t.policy } : t.policy,
        version: t.version ?? "",
      })),
    };
  }

  async hello(): Promise<Data> {
    const answer = await this.http.json("POST", "/v1/sessions", this.helloBody());
    this.session = answer.session_id;
    this.heartbeat = Number(answer.heartbeat ?? 5);
    for (const refused of answer.refused ?? []) {
      console.error(`the engine refused ${refused.type}: ${refused.why}`);
    }
    return answer;
  }

  stop(): void {
    this.stopping = true;
  }

  /** Serve until `stop()`; `ready(answer)` once registered. */
  async run(ready?: (answer: Data) => void): Promise<void> {
    const answer = await this.hello();
    ready?.(answer);
    const beat = setInterval(() => void this.beat(), this.heartbeat * 1000);
    try {
      await Promise.all(Array.from({ length: this.concurrency }, () => this.loop()));
    } finally {
      clearInterval(beat);
      if (this.session) await this.http.request("DELETE", `/v1/sessions/${this.session}`).catch(() => {});
    }
  }

  private async beat(): Promise<void> {
    try {
      const response = await this.http.request("POST", `/v1/sessions/${this.session}/beat`);
      if (response.status === 404) await this.hello(); // expired, or the engine restarted
    } catch (error) {
      console.error(`beat: ${String(error)}`);
    }
  }

  private async loop(): Promise<void> {
    while (!this.stopping) {
      try {
        const response = await this.http.request("POST", `/v1/sessions/${this.session}/poll`, {
          operation: op(),
          wait: 20,
        });
        if (response.status === 404) {
          await this.hello();
          continue;
        }
        if (response.status === 204) continue;
        if (response.status >= 400) {
          await new Promise((r) => setTimeout(r, 1000));
          continue;
        }
        await this.runTask(await response.json());
      } catch (error) {
        console.error(String(error)); // the engine is away: the attempt is its to settle
        await new Promise((r) => setTimeout(r, 1000));
      }
    }
  }

  async runTask(task: Data): Promise<void> {
    const agent = this.agents.get(task.type);
    const ctx = new Context(this, this.http, task);
    const data: Data = structuredClone(task.data ?? {});
    let request: Data;
    try {
      if (!agent) throw new Error(`this worker does not serve ${task.type}`);
      const state = agent.states[task.state];
      if (!state) throw new Error(`${agent.name} has no state ${task.state}`);
      const result = await state(ctx, data);
      request = outcomeRequest(typeof result === "string" ? next(result) : result, data, ctx);
    } catch (error) {
      request = { fault: error instanceof Error ? `${error.name}: ${error.message}` : String(error) };
    }
    await this.http.request(
      "POST",
      `/v1/attempts/${task.attempt_id}/complete`,
      { operation: op(), ...request },
      { [CREDENTIAL]: task.credential },
    );
    this.ran++;
  }

  /** Run a tool the engine authorized; the report it journals. */
  async execute(instruction: Data): Promise<Data> {
    const tool = this.tools.get(instruction.effect);
    if (!tool) {
      return { outcome: "failed", error: { class: "invalid", message: `no tool ${instruction.effect}`, sent: false } };
    }
    try {
      const result = await tool.handler(instruction.arguments ?? {}, {
        key: instruction.key ?? null,
        attempt: instruction.attempt ?? 1,
      });
      return { outcome: "completed", result };
    } catch (error) {
      if (error instanceof EffectError) {
        const outcome = error.cls === "indeterminate" ? "unknown" : "failed";
        return { outcome, error: { class: error.cls, message: error.message, code: error.code } };
      }
      return { outcome: "failed", error: { class: "failed", message: String(error) } };
    }
  }
}

/** The request a worker sends for a state's outcome (the engine validates it). */
export function outcomeRequest(outcome: Outcome, data: Data, ctx: Context): Data {
  const common: Data = {
    data,
    signals: ctx.signalsSent,
    notes: ctx.notes,
    signals_seen: ctx.signalsSeen,
    spawns: {},
    attach: {},
  };
  switch (outcome.kind) {
    case "done":
      return { ...common, done: true };
    case "state":
      return { ...common, state: outcome.state };
    case "spawn":
      return { ...common, spawns: outcome.children, state: outcome.then };
    case "wait":
      return { ...common, wait: outcome.wait, then: outcome.then };
  }
}
