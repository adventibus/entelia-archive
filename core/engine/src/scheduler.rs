//! Runs and the scheduler: starting runs and children with resolved pins, applying messages,
//! resolving waits, carrying out intents, leasing a step to a live worker and committing its
//! checked outcome (protocol §5–§6).

use crate::core::*;
use crate::schema;
use entelia_kernel::*;
use entelia_store::{root_of, StoreError};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::oneshot;

impl Engine {
    #[allow(clippy::too_many_arguments)]
    fn new_record(&self, t: &AgentType, id: &str, parent: Option<&str>, name: Option<&str>, input: Obj, pins: Map<String, Value>, unresolved: &[String]) -> Record {
        let mut r = Record::new(id, &t.name, &t.start);
        r.parent = parent.map(String::from);
        r.name = name.map(String::from);
        r.input = input;
        r.code = t.digest.clone();
        r.definition = obj(json!({"name": t.name, "version": t.version, "code": t.digest}));
        r.bindings = pins;
        if !unresolved.is_empty() {
            r.notes.insert("unresolved".into(), json!(unresolved));
        }
        r
    }

    /// Start a run (`POST /api/runs`).
    pub fn start_run(&self, body: &Value) -> Result<Value, Refused> {
        let agent = body.get("agent").and_then(Value::as_str).filter(|s| !s.is_empty()).ok_or_else(|| refused(400, "'agent' names the agent to run"))?;
        let t = self.pick_agent(agent, body.get("version").and_then(Value::as_str))?;
        let input = body.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
        if let Some(schema) = &t.input {
            schema::validate(schema, &Value::Object(input.clone())).map_err(|e| refused(400, format!("input for {agent} is invalid: {e}")))?;
        }
        let id = match body.get("run").or(body.get("root")).and_then(Value::as_str) {
            Some(id) => id.to_string(),
            None => format!("{}-{}", t.name.replace(':', "-"), &short_id()[..8]),
        };
        if id.is_empty() || id.contains('/') {
            return Err(refused(400, format!("{id:?} cannot name a run")));
        }
        let allow = strings(body.get("allow"));
        let (pins, report) = self.resolve_requirements(&t, &Map::new(), &allow);
        let unresolved: Vec<String> = report.iter().filter(|r| r.required && r.reason.is_some()).map(|r| format!("{}: {}", r.effect, r.reason.clone().unwrap_or_default())).collect();
        let mut record = self.new_record(&t, &id, None, None, input, pins, &unresolved);
        if !allow.is_empty() {
            record.notes.insert("allow".into(), json!(allow));
        }
        if t.workspace != "none" || body.get("workspace").is_some() {
            let ws = self.workspace_for_run(&id, body.get("workspace").and_then(Value::as_str))?;
            record.workspace = Some(ws.0);
            record.workspace_mode = if ws.1 == "write" { "rw".into() } else { "ro".into() };
        }
        if !self.store.create(record).map_err(|e| refused(500, e.to_string()))? {
            return Err(refused(409, format!("{id} exists")));
        }
        self.notify();
        Ok(json!({"run": id, "agent": t.name, "version": t.version, "runnable": unresolved.is_empty(), "unresolved": unresolved}))
    }

    pub fn signal(&self, agent_id: &str, signal: &Value) -> Result<(), Refused> {
        if let Some(problem) = signal_problem(signal) {
            return Err(refused(400, problem));
        }
        let record = self.store.load(agent_id).map_err(|_| refused(404, format!("no agent {agent_id}")))?;
        if record.ended() {
            return Err(refused(409, format!("{agent_id} has ended ({}); it takes no more signals", record.status)));
        }
        if signal_name(signal) == "KILL" {
            self.store.kill(agent_id).map_err(|e| refused(500, e.to_string()))?;
            self.abandon_agent(agent_id);
        } else {
            let id = format!("user/{}", short_id());
            self.store.append_inbox(agent_id, &id, &json!({"kind": "signal", "signal": signal}), None).map_err(|e| refused(409, e.to_string()))?;
        }
        self.notify();
        Ok(())
    }

    pub fn answer(&self, question_id: &str, answer: &Value, by: &str) -> Result<(), Refused> {
        let agent_id = match question_id.rsplit_once("/question/") {
            Some((head, _)) if !head.is_empty() => head.rsplitn(3, '/').last().unwrap_or(head),
            _ => return Err(refused(400, format!("{question_id} is not a question id"))),
        };
        let qid = question_id.to_string();
        let check = |r: &Record| apply_answer(r, &qid, answer, by).map(|_| ()).map_err(|e| e.to_string());
        let stored = self
            .store
            .append_inbox(agent_id, question_id, &json!({"kind": "answer", "question_id": question_id, "answer": answer, "by": by}), Some(&check))
            .map_err(|e| refused(409, e.to_string()))?;
        if !stored {
            return Err(refused(409, format!("{question_id} is already answered")));
        }
        self.notify();
        Ok(())
    }

    pub fn row(&self, r: &Record) -> Value {
        let lease = self.store.lease(&r.id).ok().flatten();
        let unresolved = r.notes.get("unresolved").cloned();
        let view_name = if unresolved.is_some() && !r.ended() { "unrunnable".to_string() } else { view(r, lease.as_ref(), now()) };
        json!({
            "id": r.id, "agent": r.agent, "version": r.definition.get("version"), "parent": r.parent, "name": r.name,
            "state": r.state, "step": r.step, "revision": r.revision, "status": r.status, "view": view_name,
            "reasons": r.reasons, "error": r.error, "published": sorted_keys(&r.published), "children": r.children,
            "workspace": r.workspace, "effects": r.bindings.iter().map(|(k, v)| (k.clone(), v["version"].clone())).collect::<Map<String, Value>>(),
            "unresolved": unresolved, "result": r.data.get("result"),
        })
    }

    pub fn agent_detail(&self, agent_id: &str) -> Result<Value, Refused> {
        let r = self.store.load(agent_id).map_err(|_| refused(404, "no such agent"))?;
        let mut row = self.row(&r);
        row["input"] = json!(r.input);
        row["data"] = json!(r.data);
        row["notes"] = json!(r.notes);
        row["pins"] = json!(r.bindings);
        row["published_refs"] = json!(r.published);
        Ok(row)
    }

    pub fn run_view(&self, run: &str) -> Result<Value, Refused> {
        let tree = self.store.tree(run).map_err(|e| refused(500, e.to_string()))?;
        let root = tree.iter().find(|r| r.id == run).ok_or_else(|| refused(404, format!("no run {run}")))?;
        let mut row = self.row(root);
        row["input"] = json!(root.input);
        row["tree"] = json!(tree.iter().map(|r| self.row(r)).collect::<Vec<_>>());
        Ok(row)
    }

    pub fn runs(&self) -> Value {
        json!(self
            .store
            .roots()
            .unwrap_or_default()
            .iter()
            .map(|root| {
                let tree = self.store.tree(&root.id).unwrap_or_default();
                let mut views: BTreeMap<String, i64> = BTreeMap::new();
                for r in &tree {
                    *views.entry(self.row(r)["view"].as_str().unwrap_or("").to_string()).or_default() += 1;
                }
                let mut row = self.row(root);
                row["agents"] = json!(tree.len());
                row["views"] = json!(views);
                row["questions"] = json!(tree.iter().map(|r| r.reasons.iter().filter(|x| x.get("kind") == Some(&json!("answer"))).count()).sum::<usize>());
                row
            })
            .collect::<Vec<_>>())
    }

    pub fn questions(&self, run: Option<&str>) -> Value {
        let mut found = vec![];
        for root in self.store.roots().unwrap_or_default() {
            if run.is_some_and(|r| r != root.id) {
                continue;
            }
            for r in self.store.tree(&root.id).unwrap_or_default() {
                for x in &r.reasons {
                    if x.get("kind") == Some(&json!("answer")) {
                        let mut q = Map::new();
                        q.insert("run".into(), json!(root.id));
                        q.insert("agent".into(), json!(r.id));
                        for (k, v) in x {
                            q.insert(k.clone(), v.clone());
                        }
                        found.push(Value::Object(q));
                    }
                }
            }
        }
        json!(found)
    }

    // ---- the executor --------------------------------------------------------------------
    pub async fn executor(self: Arc<Self>) {
        loop {
            self.tick();
            let pause = tokio::time::sleep(Duration::from_secs_f64(self.cfg.scan_every.max(0.01)));
            tokio::select! { _ = pause => {}, _ = self.wake.notified() => {} }
        }
    }

    fn tick(self: &Arc<Self>) {
        let held = self.maintenance();
        let work = match self.store.scan_work() {
            Ok(work) => work,
            Err(e) => {
                eprintln!("scan: {e}");
                return;
            }
        };
        for record in work {
            if self.running.lock().unwrap().contains(&record.id) {
                continue;
            }
            if let Err(e) = self.process(record.clone(), held) {
                match e {
                    StoreError::Busy(_) | StoreError::Conflict(_) => {}
                    other => eprintln!("{}: {other}", record.id),
                }
            }
        }
    }

    fn process(self: &Arc<Self>, record: Record, held: bool) -> Result<(), StoreError> {
        if self.store.lease(&record.id)?.is_some_and(|l| l.valid(now())) {
            return Ok(());
        }
        let record = self.apply_inbox(record)?;
        let record = self.retry_resolution(record)?;
        let record = self.resolve_waits(record)?;
        let record = self.carry_out(record)?;
        let version = record.definition.get("version").and_then(Value::as_str).unwrap_or("").to_string();
        if !held
            && is_runnable(&record, None, now())
            && !record.notes.contains_key("unresolved")
            && self.agent_live(&record.agent, &version)
            && self.lifecycle_of("agent", &record.agent, &version) != "retired"
        {
            self.start(record);
        }
        Ok(())
    }

    pub fn control(&self, record: &Record, change: impl Fn(&Record) -> Result<Record, KernelError> + Send + Sync, kind: &str, detail: Value) -> Result<Record, StoreError> {
        let detail = detail.as_object().cloned().unwrap_or_default();
        let saved = self.store.commit_control(&record.id, record.revision, change, now(), kind, detail)?;
        if saved.revision != record.revision {
            self.notify();
        }
        Ok(saved)
    }

    /// A run whose required effects did not resolve tries again: a worker may have come.
    fn retry_resolution(&self, record: Record) -> Result<Record, StoreError> {
        if !record.notes.contains_key("unresolved") || record.ended() {
            return Ok(record);
        }
        let version = record.definition.get("version").and_then(Value::as_str).unwrap_or("").to_string();
        let Some(t) = self.definition("agent", &record.agent, &version).and_then(|d| AgentType::from_definition(&d).ok()) else { return Ok(record) };
        let allow = strings(record.notes.get("allow"));
        let inherited = match &record.parent {
            Some(parent) => self.store.find(parent)?.map(|p| p.bindings).unwrap_or_default(),
            None => Map::new(),
        };
        let (pins, report) = self.resolve_requirements(&t, &inherited, &allow);
        if report.iter().any(|r| r.required && r.reason.is_some()) {
            return Ok(record);
        }
        self.control(&record, move |r| {
            let mut out = r.clone();
            out.bindings = pins.clone();
            out.notes.remove("unresolved");
            Ok(out)
        }, "resolved", json!({}))
    }

    fn apply_inbox(&self, mut record: Record) -> Result<Record, StoreError> {
        for item in self.store.read_inbox(&record.id, record.inbox_applied)? {
            let message = item["message"].clone();
            let n = item["n"].as_i64().unwrap_or(0);
            let kind = message.get("kind").and_then(Value::as_str).unwrap_or("").to_string();
            let mut problem = match kind.as_str() {
                "signal" => signal_problem(message.get("signal").unwrap_or(&Value::Null)),
                "answer" => apply_answer(&record, message["question_id"].as_str().unwrap_or(""), &message["answer"], message.get("by").and_then(Value::as_str).unwrap_or("person"))
                    .err()
                    .map(|e| format!("answer not applied: {e}")),
                _ => Some("not a message".to_string()),
            };
            if problem.is_none() && record.ended() {
                problem = Some("arrived as it ended".into());
            }
            if let Some(problem) = problem {
                let payload = message.get("signal").or(message.get("answer")).cloned().unwrap_or(message.clone());
                record = self.control(&record, |r| Ok(undeliver(r, payload.clone(), &problem, Some(n))), "undelivered", json!({"message_id": item["id"], "reason": problem}))?;
                continue;
            }
            let m = message.clone();
            let change = move |r: &Record| -> Result<Record, KernelError> {
                let mut out = match kind.as_str() {
                    "answer" => apply_answer(r, m["question_id"].as_str().unwrap_or(""), &m["answer"], m.get("by").and_then(Value::as_str).unwrap_or("person")).unwrap_or_else(|_| r.clone()),
                    _ => apply_signal(r, &m["signal"])?,
                };
                out.inbox_applied = n;
                Ok(out)
            };
            let (label, detail) = match message.get("kind").and_then(Value::as_str) {
                Some("answer") => ("answer", json!({"question_id": message["question_id"]})),
                _ => ("signal", json!({"signal": signal_name(&message["signal"])})),
            };
            record = self.control(&record, change, label, detail)?;
        }
        Ok(record)
    }

    fn child_view(&self, child: &Record, parent: &Record) -> ChildView {
        let view = ChildView::of(child);
        if view.fault.is_none() {
            return view;
        }
        let ending = ["CONT", "TERM", "KILL"];
        for intent in parent.pending_intents() {
            if intent.get("kind") == Some(&json!("signal"))
                && intent.get("target") == Some(&json!(child.id))
                && ending.contains(&signal_name(intent.get("signal").unwrap_or(&Value::Null)).as_str())
            {
                return ChildView { status: child.status.clone(), fault: None };
            }
        }
        for item in self.store.read_inbox(&child.id, child.inbox_applied).unwrap_or_default() {
            let m = &item["message"];
            if m.get("kind") == Some(&json!("signal")) && ending.contains(&signal_name(m.get("signal").unwrap_or(&Value::Null)).as_str()) {
                return ChildView { status: child.status.clone(), fault: None };
            }
        }
        view
    }

    fn resolve_waits(&self, record: Record) -> Result<Record, StoreError> {
        let waits: Vec<&Obj> = record.reasons.iter().filter(|r| matches!(r.get("kind").and_then(Value::as_str), Some("join" | "sleep" | "answer"))).collect();
        if waits.is_empty() || record.ended() {
            return Ok(record);
        }
        let mut views = BTreeMap::new();
        for reason in &waits {
            for name in strings(reason.get("children")) {
                if let Some(id) = record.children.get(&name).and_then(Value::as_str) {
                    if let Some(child) = self.store.find(id)? {
                        views.insert(name.clone(), self.child_view(&child, &record));
                    }
                }
            }
        }
        let t = now();
        let resolved = resolve_wait(&record, &views, t);
        if resolved == record {
            return Ok(record);
        }
        let wake = resolved.wake.as_ref().and_then(|w| w.get("kind").cloned()).unwrap_or(Value::Null);
        self.control(&record, |r| Ok(resolve_wait(r, &views, t)), "woke", json!({"wake": wake}))
    }

    fn carry_out(&self, mut record: Record) -> Result<Record, StoreError> {
        let pending: Vec<Obj> = record.pending_intents().into_iter().cloned().collect();
        for intent in pending {
            let id = intent.get("id").and_then(Value::as_str).unwrap_or("").to_string();
            if record.reason("fault").and_then(|f| f.get("intent")) == Some(&json!(id)) {
                continue;
            }
            let mut detail = json!({"intent": id});
            match intent.get("kind").and_then(Value::as_str) {
                Some("spawn") => {
                    let target = intent.get("agent").and_then(Value::as_str).unwrap_or("").to_string();
                    match self.pick_agent(&target, intent.get("version").and_then(Value::as_str)) {
                        Err(e) => {
                            let error = format!("cannot spawn {} ({target}): {}", intent.get("name").and_then(Value::as_str).unwrap_or(""), e.message);
                            return self.control(&record, |r| Ok(spawn_fault(r, &error, &id)), "fault", json!({"intent": id}));
                        }
                        Ok(child_type) => {
                            let input = intent.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
                            let allow = strings(intent.get("allow"));
                            let (pins, report) = self.resolve_requirements(&child_type, &record.bindings, &allow);
                            let unresolved: Vec<String> = report.iter().filter(|r| r.required && r.reason.is_some()).map(|r| format!("{}: {}", r.effect, r.reason.clone().unwrap_or_default())).collect();
                            let mut child = self.new_record(&child_type, &id, Some(&record.id), intent.get("name").and_then(Value::as_str), input, pins, &unresolved);
                            if !allow.is_empty() {
                                child.notes.insert("allow".into(), json!(allow));
                            }
                            self.store.create(child)?;
                        }
                    }
                }
                _ => {
                    let target = intent.get("target").and_then(Value::as_str).unwrap_or("").to_string();
                    let signal = intent.get("signal").cloned().unwrap_or(Value::Null);
                    match self.store.find(&target)? {
                        None => detail["outcome"] = json!(format!("no agent {target}: the signal was not delivered")),
                        Some(_) if signal_name(&signal) == "KILL" => {
                            self.store.kill(&target)?;
                            self.abandon_agent(&target);
                        }
                        Some(_) => match self.store.append_inbox(&target, &id, &json!({"kind": "signal", "signal": signal}), None) {
                            Ok(_) | Err(StoreError::Ended(_)) => {}
                            Err(e) => return Err(e),
                        },
                    }
                }
            }
            record = self.control(&record, |r| mark_intent_done(r, &id), "intent", detail)?;
        }
        Ok(record)
    }

    fn start(self: &Arc<Self>, record: Record) {
        self.running.lock().unwrap().insert(record.id.clone());
        let engine = self.clone();
        tokio::spawn(async move {
            let id = record.id.clone();
            engine.step(record).await;
            engine.running.lock().unwrap().remove(&id);
            engine.notify();
        });
    }

    async fn step(self: &Arc<Self>, record: Record) {
        let version = record.definition.get("version").and_then(Value::as_str).unwrap_or("").to_string();
        let Some(agent_type) = self.definition("agent", &record.agent, &version).and_then(|d| AgentType::from_definition(&d).ok()) else { return };
        let Ok(Some(mut lease)) = self.store.try_acquire(&record.id, &self.owner, self.cfg.lease_ttl, now()) else { return };
        let Ok(record) = self.store.load(&record.id) else { return };
        if !self.store.read_inbox(&record.id, record.inbox_applied).unwrap_or_default().is_empty() || !is_runnable(&record, None, now()) {
            let _ = self.store.release(&record.id, &lease);
            return;
        }
        let (tx, mut rx) = oneshot::channel();
        let attempt = Arc::new(Attempt {
            id: format!("{}@{}", record.id, lease.epoch),
            record: record.clone(),
            lease: lease.clone(),
            credential: token(),
            agent_type,
            created: Instant::now(),
            state: Mutex::new(AttemptState::default()),
            outcome: Mutex::new(Some(tx)),
        });
        {
            let mut hub = self.hub.lock().unwrap();
            hub.attempts.insert(attempt.id.clone(), attempt.clone());
            hub.pending.push_back(attempt.id.clone());
        }
        self.changed.notify_waiters();
        let outcome = loop {
            let renew = tokio::time::sleep(Duration::from_secs_f64(self.cfg.beat));
            tokio::select! {
                got = &mut rx => break got.ok(),
                _ = renew => {
                    match self.store.renew(&record.id, &lease, self.cfg.lease_ttl, now()) {
                        Ok(Some(renewed)) => lease = renewed,
                        _ => break None,
                    }
                }
            }
        };
        {
            let mut hub = self.hub.lock().unwrap();
            hub.attempts.remove(&attempt.id);
            hub.pending.retain(|a| a != &attempt.id);
            for s in hub.sessions.values_mut() {
                s.held.remove(&attempt.id);
            }
        }
        let Some(outcome) = outcome else {
            let _ = self.store.release(&record.id, &lease);
            return;
        };
        let outcome = self.checked(&record, &attempt.agent_type, outcome);
        match self.store.commit_step(&record.id, &lease, record.step, &outcome, now()) {
            Ok(_) => {}
            Err(StoreError::Kernel(e)) => {
                let fault = Outcome::Fault(Fault { error: format!("invalid transition: {e}"), crossings: vec![] });
                if self.store.commit_step(&record.id, &lease, record.step, &fault, now()).is_err() {
                    let _ = self.store.release(&record.id, &lease);
                }
            }
            Err(e) => {
                if !matches!(e, StoreError::Unread(_)) {
                    eprintln!("{}: step {} not committed: {e}", record.id, record.step);
                }
                let _ = self.store.release(&record.id, &lease);
            }
        }
        self.notify();
    }

    fn checked(&self, record: &Record, t: &AgentType, outcome: Outcome) -> Outcome {
        let Outcome::Transition(tr) = &outcome else { return outcome };
        for (_, target, _) in &tr.spawns {
            if !t.may_spawn(target) {
                return Outcome::Fault(Fault { error: format!("agent {} may not spawn {target}", t.name), crossings: tr.crossings.clone() });
            }
        }
        if tr.done && !record.terminating {
            let ending: HashSet<String> = tr
                .signals
                .iter()
                .filter(|(_, s)| matches!(signal_name(s).as_str(), "TERM" | "KILL"))
                .map(|(target, _)| target.clone())
                .collect();
            let mut live = vec![];
            for (name, child) in &record.children {
                let child = child.as_str().unwrap_or("");
                if ending.contains(child) {
                    continue;
                }
                if self.store.find(child).ok().flatten().is_some_and(|c| !c.ended()) {
                    live.push(name.clone());
                }
            }
            if !live.is_empty() {
                live.sort();
                return Outcome::Fault(Fault {
                    error: format!("{} finished while children are live: {} (join them, or end them with TERM or KILL, before finishing)", record.agent, live.join(", ")),
                    crossings: tr.crossings.clone(),
                });
            }
        }
        outcome
    }

    // ---- tasks ---------------------------------------------------------------------------
    pub async fn poll(&self, session: &str, operation: &str, wait: f64) -> Result<Option<Value>, Refused> {
        let deadline = Instant::now() + Duration::from_secs_f64(wait.clamp(0.0, 60.0));
        {
            let mut hub = self.hub.lock().unwrap();
            let s = hub.sessions.get_mut(session).ok_or_else(|| refused(404, "no such session (expired or closed): open a new one"))?;
            s.beat = Instant::now();
            if let Some(given) = s.polls.get(operation).cloned() {
                let held = hub.attempts.get(&given).cloned();
                return Ok(held.filter(|a| a.outcome.lock().unwrap().is_some()).map(|a| self.task(&a)));
            }
        }
        loop {
            let notified = self.changed.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if let Some(attempt) = self.take(session, operation) {
                return Ok(Some(self.task(&attempt)));
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() || tokio::time::timeout(remaining, notified).await.is_err() {
                return Ok(None);
            }
        }
    }

    fn take(&self, session: &str, operation: &str) -> Option<Arc<Attempt>> {
        let mut hub = self.hub.lock().unwrap();
        let serves = hub.sessions.get(session).map(|s| s.agents.clone())?;
        let position = hub.pending.iter().position(|id| {
            hub.attempts.get(id).is_some_and(|a| serves.contains(&(a.agent_type.name.clone(), a.agent_type.version.clone())))
        })?;
        let id = hub.pending.remove(position)?;
        let attempt = hub.attempts.get(&id).cloned()?;
        attempt.state.lock().unwrap().session = Some(session.to_string());
        let s = hub.sessions.get_mut(session)?;
        s.held.insert(id.clone());
        s.polls.insert(operation.to_string(), id);
        if s.polls.len() > 256 {
            if let Some(first) = s.polls.keys().next().cloned() {
                s.polls.remove(&first);
            }
        }
        Some(attempt)
    }

    fn task(&self, a: &Attempt) -> Value {
        let r = &a.record;
        let effects: Map<String, Value> = r.bindings.iter().map(|(k, v)| (k.clone(), v["version"].clone())).collect();
        // What a model-driven agent needs to offer its effects as tools: description and schema.
        let specs: Map<String, Value> = r
            .bindings
            .iter()
            .filter_map(|(k, v)| {
                let d = self.definition("effect", k, v["version"].as_str()?)?;
                Some((k.clone(), json!({"version": v["version"], "description": d.get("description").cloned().unwrap_or(json!("")),
                                       "input_schema": d.get("input_schema").cloned().unwrap_or(json!({"type": "object"})),
                                       "policy": v["policy"]})))
            })
            .collect();
        let workspace = self.workspace_of(r).map(|(id, access)| json!({"id": id, "access": access})).unwrap_or(Value::Null);
        json!({
            "kind": "agent", "attempt_id": a.id, "credential": a.credential,
            "run_id": root_of(&r.id), "agent_id": r.id, "name": r.name,
            "type": a.agent_type.name, "version": a.agent_type.version,
            "state": r.state, "step": r.step, "lease_epoch": a.lease.epoch,
            "input": r.input, "data": r.data,
            "wake": r.wake.clone().map(Value::Object).unwrap_or(json!({})),
            "mailbox": r.mailbox.iter().map(|m| m.get("message").cloned().unwrap_or(Value::Null)).collect::<Vec<_>>(),
            "children": r.children, "effects": effects, "specs": specs, "workspace": workspace,
        })
    }

    pub fn children_of(&self, a: &Attempt) -> Value {
        let mut out = vec![];
        for (name, id) in &a.record.children {
            let id = id.as_str().unwrap_or("");
            if let Ok(Some(child)) = self.store.find(id) {
                let mut row = self.row(&child);
                row["name"] = json!(name);
                out.push(row);
            }
        }
        json!(out)
    }

    pub fn complete(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let operation = op_of(body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let outcome = self.outcome_of(a, body);
        if let Some(sender) = a.outcome.lock().unwrap().take() {
            let _ = sender.send(outcome);
        }
        let answer = json!({"accepted": true});
        a.state.lock().unwrap().responses.insert(operation, answer.clone());
        Ok(answer)
    }

    /// The worker's outcome (protocol §6.2), checked against the agent type.
    fn outcome_of(&self, a: &Attempt, body: &Value) -> Outcome {
        let (published, crossings, blocked) = {
            let s = a.state.lock().unwrap();
            (s.published.clone(), s.invocations.clone(), s.blocked.clone())
        };
        if let Some(blocked) = blocked {
            return Outcome::Fault(Fault { error: format!("blocked: {blocked}"), crossings });
        }
        let fault = |why: String| Outcome::Fault(Fault { error: why, crossings: crossings.clone() });
        let o = body.get("outcome").cloned().unwrap_or(Value::Null);
        if let Some(f) = o.get("fault") {
            let text = f.as_str().map(String::from).unwrap_or(f.to_string());
            return fault(text.chars().take(2000).collect());
        }
        let states = &a.agent_type.states;
        let known = |name: Option<&Value>| -> Result<String, String> {
            match name {
                Some(Value::String(s)) if states.contains(s) => Ok(s.clone()),
                other => Err(format!("the worker's outcome names no state of {}: {:?}", a.agent_type.name, other)),
            }
        };
        let mut data = body.get("data").and_then(Value::as_object).cloned().unwrap_or_default();
        let mut spawns = vec![];
        if let Some(Value::Object(given)) = body.get("spawns") {
            for (name, child) in given {
                let agent = child.get("agent").and_then(Value::as_str).unwrap_or("").to_string();
                let input = child.get("input").and_then(Value::as_object).cloned().unwrap_or_default();
                spawns.push((name.clone(), agent, input));
            }
        }
        let signals = body.get("signals").and_then(Value::as_array).map(|a| a.iter().filter_map(|s| Some((s.get(0)?.as_str()?.to_string(), s.get(1)?.clone()))).collect()).unwrap_or_default();
        let mut t = Transition {
            spawns,
            signals,
            published,
            signals_seen: body.get("signals_seen").and_then(Value::as_u64).unwrap_or(0) as usize,
            notes: body.get("notes").and_then(Value::as_object).cloned().unwrap_or_default(),
            crossings: crossings.clone(),
            ..Default::default()
        };
        if let Some(result) = o.get("finish") {
            data.insert("result".into(), result.clone());
            t.done = true;
        } else if let Some(wait) = o.get("wait").and_then(Value::as_object) {
            let then = match known(o.get("then")) {
                Ok(s) => s,
                Err(e) => return fault(e),
            };
            let kernel_wait = if let Some(names) = wait.get("join") {
                if let Some(on_fault) = wait.get("on_fault").filter(|v| !v.is_null()) {
                    if let Err(e) = known(Some(on_fault)) {
                        return fault(e);
                    }
                }
                json!({"kind": "join", "children": names, "on_fault": wait.get("on_fault").cloned().unwrap_or(Value::Null), "timeout": wait.get("timeout").cloned().unwrap_or(Value::Null), "messages": wait.get("messages").and_then(Value::as_bool).unwrap_or(false)})
            } else if let Some(seconds) = wait.get("sleep") {
                json!({"kind": "sleep", "seconds": seconds})
            } else if let Some(q) = wait.get("answer").and_then(Value::as_object) {
                let mut w = q.clone();
                w.insert("kind".into(), json!("answer"));
                Value::Object(w)
            } else {
                return fault("a wait is one of join, sleep, answer".into());
            };
            t.wait = kernel_wait.as_object().cloned();
            t.then = Some(then);
        } else {
            match known(o.get("goto")) {
                Ok(s) => t.state = Some(s),
                Err(e) => return fault(e),
            }
        }
        t.data = data;
        Outcome::Transition(t)
    }
}
