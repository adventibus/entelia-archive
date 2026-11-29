//! Invocations (protocol §7–§9): the engine authorizes an effect call, journals it, signs a
//! token the effect worker checks, and commits the result reference the worker reports. Effect
//! data never passes through here.

use crate::core::*;
use base64::Engine as _;
use entelia_kernel::Record;
use entelia_store::root_of;
use hmac::{Hmac, Mac};
use serde_json::{json, Map, Value};
use sha2::Sha256;

const B64: base64::engine::GeneralPurpose = base64::engine::general_purpose::URL_SAFE_NO_PAD;

fn result_path(run: &str, invocation: &str) -> String {
    format!("results/{run}/{invocation}.json")
}

/// Sign token claims with the engine's invocation key (protocol §7).
pub fn sign(key: &[u8], claims: &Value) -> String {
    let body = B64.encode(serde_json::to_vec(claims).unwrap_or_default());
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("any key length");
    mac.update(body.as_bytes());
    format!("{body}.{}", B64.encode(mac.finalize().into_bytes()))
}

/// The claims of a token this key signed, or why not.
pub fn verify(key: &[u8], token: &str) -> Result<Value, String> {
    let (body, signature) = token.split_once('.').ok_or("not a token")?;
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("any key length");
    mac.update(body.as_bytes());
    let given = B64.decode(signature).map_err(|_| "bad signature encoding")?;
    mac.verify_slice(&given).map_err(|_| "bad signature")?;
    let claims: Value = serde_json::from_slice(&B64.decode(body).map_err(|_| "bad claims encoding")?).map_err(|_| "bad claims")?;
    if claims["exp"].as_f64().unwrap_or(0.0) < now() {
        return Err("expired".into());
    }
    Ok(claims)
}

impl Engine {
    fn invocation(&self, id: &str) -> Option<Value> {
        self.store.doc("invocation", id).ok().flatten()
    }

    fn save_invocation(&self, inv: &Value) {
        let id = inv["id"].as_str().unwrap_or("").to_string();
        let _ = self.store.put_doc("invocation", &id, inv);
    }

    fn key_for(record: &Record, effect: &str, body: &Value, counts: &mut std::collections::HashMap<String, u64>) -> String {
        if let Some(k) = body.get("key").and_then(Value::as_str).filter(|k| !k.is_empty()) {
            return k.to_string();
        }
        if let Some(name) = body.get("call_name").and_then(Value::as_str).filter(|k| !k.is_empty()) {
            return record.key(&["call", name]);
        }
        let n = counts.entry(effect.to_string()).or_insert(0);
        *n += 1;
        record.key(&[&format!("{effect}#{n}")])
    }

    /// An effect intent from an agent attempt (`POST /v2/attempts/{a}/invocations`).
    pub fn intent(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let operation = op_of(body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let answer = self.decide(a, body)?;
        let mut state = a.state.lock().unwrap();
        if matches!(answer["decision"].as_str(), Some("blocked")) {
            state.blocked = Some(answer["reason"].as_str().unwrap_or("").to_string());
        }
        state.invocations.push(json!({"effect": body["effect"], "decision": answer["decision"], "invocation": answer.get("invocation_id")}));
        state.responses.insert(operation, answer.clone());
        Ok(answer)
    }

    fn decide(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let effect = body.get("effect").and_then(Value::as_str).unwrap_or("").to_string();
        let digest = body.get("digest").and_then(Value::as_str).unwrap_or("").to_string();
        if a.state.lock().unwrap().blocked.is_some() {
            return Ok(json!({"decision": "blocked", "reason": "an earlier invocation in this step is blocked"}));
        }
        let Some(pin) = a.record.bindings.get(&effect).cloned() else {
            return Ok(json!({"decision": "refused", "reason": format!("{effect} is not among this agent's resolved effects")}));
        };
        let policy = pin.pointer("/policy/kind").and_then(Value::as_str).unwrap_or("non_repeatable").to_string();
        let version = pin["version"].as_str().unwrap_or("").to_string();
        let key = {
            let mut state = a.state.lock().unwrap();
            Self::key_for(&a.record, &effect, body, &mut state.counts)
        };
        let run = root_of(&a.record.id).to_string();
        let mut generation = 0;
        if let Some(previous) = self.store.doc("invocation-key", &key).ok().flatten().and_then(|k| k["invocation"].as_str().and_then(|i| self.invocation(i))) {
            if previous["digest"] != json!(digest) {
                return Ok(json!({"decision": "refused", "reason": format!("key {key} was used for another request; a key names one request")}));
            }
            generation = previous["generation"].as_i64().unwrap_or(0);
            let status = previous["status"].as_str().unwrap_or("");
            let in_flight = status == "sent" && previous["expires"].as_f64().unwrap_or(0.0) + self.cfg.grace > now();
            match (status, policy.as_str()) {
                ("completed", p) if p != "read_only" => return Ok(self.recorded(&previous)),
                (_, "read_only") => {}
                ("sent", _) if in_flight => return Ok(json!({"decision": "pending", "invocation_id": previous["id"]})),
                ("sent" | "indeterminate", "non_repeatable") => {
                    return Ok(json!({"decision": "blocked", "invocation_id": previous["id"],
                        "reason": format!("{effect}: invocation {} may have run (status {status}); an operator must resolve it", previous["id"].as_str().unwrap_or(""))}));
                }
                ("replay", _) => generation += 1,
                _ => {}
            }
        }
        self.authorize(a, &effect, &version, &digest, &key, generation, &pin, &run, None)
    }

    /// Choose a live effect worker, journal the invocation, sign its token.
    #[allow(clippy::too_many_arguments)]
    fn authorize(&self, a: &Attempt, effect: &str, version: &str, digest: &str, key: &str, generation: i64, pin: &Value, run: &str, avoid: Option<&str>) -> Result<Value, Refused> {
        let agent_session = a.state.lock().unwrap().session.clone().unwrap_or_default();
        let candidates = self.effect_sessions(effect, version);
        let chosen = {
            let hub = self.hub.lock().unwrap();
            candidates.into_iter().find(|(s, _)| Some(s.as_str()) != avoid && !hub.unreachable.contains(&(agent_session.clone(), s.clone())))
        };
        let Some((worker, connectivity)) = chosen else {
            return Ok(json!({"decision": "unavailable", "reason": format!("no reachable live worker serves {effect} {version}")}));
        };
        let id = format!("inv-{}", short_id());
        let timeout = pin.pointer("/policy/timeout").and_then(Value::as_f64).unwrap_or(60.0);
        let expires = now() + timeout + self.cfg.grace;
        let needs = pin["workspace"].as_str().unwrap_or("none");
        let grant = match (needs, self.workspace_of(&a.record)) {
            ("none", _) => Value::Null,
            (_, None) => return Ok(json!({"decision": "refused", "reason": format!("{effect} needs a workspace and this run has none")})),
            (need, Some((ws, access))) => {
                let access = if need == "write" && access == "write" { "write" } else { "read" };
                match self.files.grant("workspaces", &format!("{ws}/files"), access, expires, None) {
                    Ok(mut g) => {
                        g["workspace"] = json!(ws);
                        g
                    }
                    Err(e) => return Ok(json!({"decision": "refused", "reason": format!("workspace access: {e}")})),
                }
            }
        };
        let result = self.files.object_grant("objects", &result_path(run, &id), "write", expires).map_err(|e| refused(500, e))?;
        let sent_key = if generation > 0 { format!("{key}~g{generation}") } else { key.to_string() };
        let claims = json!({"inv": id, "effect": effect, "version": version, "digest": digest, "run": run,
                            "agent": a.record.id, "key": sent_key, "grant": grant, "result": result, "exp": expires,
                            "policy": pin["policy"]});
        let token = sign(&self.invocation_key, &claims);
        let inv = json!({"id": id, "key": key, "generation": generation, "run": run, "agent": a.record.id,
                         "step": a.record.step, "state": a.record.state, "effect": effect, "version": version,
                         "digest": digest, "policy": pin["policy"], "status": "sent", "worker": worker,
                         "agent_session": agent_session, "result_ref": null, "sha256": null, "error": null,
                         "created": now(), "updated": now(), "expires": expires});
        self.save_invocation(&inv);
        let _ = self.store.put_doc("invocation-key", key, &json!({"invocation": id}));
        self.hub.lock().unwrap().inflight.insert(id.clone(), expires);
        let _ = self.store.append_event(run, &format!("{id}/sent"), &json!({"kind": "invocation", "agent": a.record.id, "invocation": id, "effect": effect, "status": "sent"}));
        Ok(json!({"decision": "invoke", "invocation_id": id, "connectivity": connectivity, "token": token,
                  "expires": expires, "key": sent_key}))
    }

    fn recorded(&self, inv: &Value) -> Value {
        let read = inv["result_ref"].as_str().and_then(|r| self.files.object_grant("objects", r, "read", now() + 600.0).ok());
        json!({"decision": "recorded", "invocation_id": inv["id"], "result_ref": inv["result_ref"], "sha256": inv["sha256"], "read": read})
    }

    /// `GET /v2/invocations/{i}`: an agent confirms a result or recovers a lost answer.
    pub fn invocation_status(&self, id: &str) -> Result<Value, Refused> {
        let inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        let mut out = json!({"invocation_id": id, "status": inv["status"], "result_ref": inv["result_ref"],
                             "sha256": inv["sha256"], "error": inv["error"]});
        if inv["status"] == "completed" {
            out["read"] = self.recorded(&inv)["read"].clone();
        }
        Ok(out)
    }

    /// `POST /v2/invocations/{i}/report`: the effect worker reports; a completed result's
    /// reference is committed before the worker answers the agent.
    pub fn report(&self, id: &str, session: Option<&str>, body: &Value) -> Result<Value, Refused> {
        op_of(body)?;
        let mut inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        if session.is_some_and(|s| inv["worker"] != json!(s)) && !self.session_serves(session.unwrap_or(""), inv["effect"].as_str().unwrap_or("")) {
            return Err(refused(403, "this session did not take that invocation"));
        }
        let status = inv["status"].as_str().unwrap_or("").to_string();
        if status == "completed" {
            return Ok(json!({"committed": true, "status": "completed"}));
        }
        if status != "sent" && status != "indeterminate" {
            return Err(refused(409, format!("invocation {id} is {status}")));
        }
        let outcome = body.get("outcome").and_then(Value::as_str).unwrap_or("");
        let run = inv["run"].as_str().unwrap_or("").to_string();
        match outcome {
            "completed" => {
                let reference = body.get("result_ref").and_then(Value::as_str).unwrap_or("").to_string();
                if reference != result_path(&run, id) {
                    return Err(refused(400, format!("the result of {id} belongs at {}", result_path(&run, id))));
                }
                inv["status"] = json!("completed");
                inv["result_ref"] = json!(reference);
                inv["sha256"] = body.get("sha256").cloned().unwrap_or(Value::Null);
            }
            "failed" => {
                inv["status"] = json!("failed");
                inv["error"] = body.get("error").cloned().unwrap_or(json!({"class": "failed"}));
            }
            "unknown" => {
                inv["status"] = json!("indeterminate");
                inv["error"] = body.get("error").cloned().unwrap_or(json!({"class": "indeterminate"}));
            }
            other => return Err(refused(400, format!("outcome is completed, failed or unknown, not {other:?}"))),
        }
        inv["updated"] = json!(now());
        self.save_invocation(&inv);
        self.hub.lock().unwrap().inflight.remove(id);
        let _ = self.store.append_event(&run, &format!("{id}/{}", inv["status"].as_str().unwrap_or("")), &json!({"kind": "invocation", "agent": inv["agent"], "invocation": id, "effect": inv["effect"], "status": inv["status"]}));
        Ok(json!({"committed": true, "status": inv["status"]}))
    }

    fn session_serves(&self, session: &str, effect: &str) -> bool {
        self.hub.lock().unwrap().sessions.get(session).is_some_and(|s| s.effects.iter().any(|(n, _)| n == effect))
    }

    /// `POST /v2/invocations/{i}/unreachable`: the agent could not reach the chosen worker;
    /// another live implementation is authorized (a new invocation under the same key).
    pub fn unreachable(&self, a: &Attempt, id: &str) -> Result<Value, Refused> {
        let mut inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        if inv["agent"] != json!(a.record.id) {
            return Err(refused(403, "not this attempt's invocation"));
        }
        if inv["status"] != "sent" {
            return Err(refused(409, format!("invocation {id} is {}", inv["status"].as_str().unwrap_or(""))));
        }
        let worker = inv["worker"].as_str().unwrap_or("").to_string();
        let agent_session = a.state.lock().unwrap().session.clone().unwrap_or_default();
        self.hub.lock().unwrap().unreachable.insert((agent_session, worker.clone()));
        inv["status"] = json!("failed");
        inv["error"] = json!({"class": "unavailable", "message": "the agent could not reach the effect worker (not sent)"});
        self.save_invocation(&inv);
        self.hub.lock().unwrap().inflight.remove(id);
        let effect = inv["effect"].as_str().unwrap_or("").to_string();
        let pin = a.record.bindings.get(&effect).cloned().unwrap_or(Value::Null);
        self.authorize(a, &effect, inv["version"].as_str().unwrap_or(""), inv["digest"].as_str().unwrap_or(""), inv["key"].as_str().unwrap_or(""),
            inv["generation"].as_i64().unwrap_or(0), &pin, inv["run"].as_str().unwrap_or(""), Some(&worker))
    }

    pub fn progress(&self, id: &str, body: &Value) -> Result<Value, Refused> {
        let inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        let run = inv["run"].as_str().unwrap_or("");
        let n = short_id();
        let _ = self.store.append_event(run, &format!("{id}/progress/{n}"), &json!({"kind": "progress", "agent": inv["agent"], "invocation": id,
            "message": body.get("message"), "fraction": body.get("fraction")}));
        Ok(json!({"ok": true}))
    }

    pub fn restore_inflight(&self) {
        let mut hub = self.hub.lock().unwrap();
        for inv in self.store.docs("invocation", "").unwrap_or_default() {
            if inv["status"] == "sent" {
                hub.inflight.insert(inv["id"].as_str().unwrap_or("").to_string(), inv["expires"].as_f64().unwrap_or(0.0));
            }
        }
    }

    /// An invocation with no report long after its token expired: its outcome is unknown.
    pub fn expire_invocations(&self) {
        let due: Vec<String> = {
            let hub = self.hub.lock().unwrap();
            hub.inflight.iter().filter(|(_, e)| **e + self.cfg.grace < now()).map(|(id, _)| id.clone()).collect()
        };
        for id in due {
            self.hub.lock().unwrap().inflight.remove(&id);
            if let Some(mut inv) = self.invocation(&id) {
                if inv["status"] == "sent" {
                    inv["status"] = json!("indeterminate");
                    inv["error"] = json!({"class": "indeterminate", "message": "no report before the token expired"});
                    inv["updated"] = json!(now());
                    self.save_invocation(&inv);
                }
            }
        }
    }

    /// An effect worker's session ended: what it was sent and never reported can no longer be
    /// reported, so its outcome is unknown now (not at the token's expiry). The journal then
    /// decides a rerun by policy: sent again, or blocked for an operator (non-repeatable).
    pub fn worker_lost(&self, session: &str) {
        let ids: Vec<String> = self.hub.lock().unwrap().inflight.keys().cloned().collect();
        for id in ids {
            let Some(mut inv) = self.invocation(&id) else { continue };
            if inv["status"] != "sent" || inv["worker"] != json!(session) {
                continue;
            }
            inv["status"] = json!("indeterminate");
            inv["error"] = json!({"class": "indeterminate", "message": "the effect worker's session ended before it reported"});
            inv["updated"] = json!(now());
            self.save_invocation(&inv);
            self.hub.lock().unwrap().inflight.remove(&id);
            let run = inv["run"].as_str().unwrap_or("").to_string();
            let _ = self.store.append_event(&run, &format!("{id}/indeterminate"), &json!({"kind": "invocation", "agent": inv["agent"], "invocation": id, "effect": inv["effect"], "status": "indeterminate"}));
        }
    }

    /// `POST /api/invocations/{i}/resolve`: an operator settles an unknown outcome.
    pub fn resolve_invocation(&self, id: &str, body: &Value) -> Result<Value, Refused> {
        let mut inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        if inv["status"] != "indeterminate" && inv["status"] != "sent" {
            return Err(refused(409, format!("invocation {id} is {}, not indeterminate", inv["status"].as_str().unwrap_or(""))));
        }
        let run = inv["run"].as_str().unwrap_or("").to_string();
        match body.get("outcome").and_then(Value::as_str) {
            Some("completed") => {
                let result = body.get("result").cloned().unwrap_or(Value::Null);
                let path = result_path(&run, id);
                let text = serde_json::to_vec(&json!({"result": result})).unwrap_or_default();
                self.files.put("objects", &path, &text).map_err(|e| refused(500, e.to_string()))?;
                inv["status"] = json!("completed");
                inv["result_ref"] = json!(path);
                inv["sha256"] = json!(hex::encode(<Sha256 as sha2::Digest>::digest(&text)));
            }
            Some("failed") => {
                inv["status"] = json!("failed");
                inv["error"] = json!({"class": "failed", "message": "resolved by an operator"});
            }
            Some("replay") => inv["status"] = json!("replay"),
            _ => return Err(refused(400, "outcome is completed, failed or replay")),
        }
        inv["updated"] = json!(now());
        self.save_invocation(&inv);
        self.hub.lock().unwrap().inflight.remove(id);
        Ok(inv)
    }

    pub fn invocations_of(&self, run: &str) -> Value {
        let mut rows: Vec<Value> = self.store.docs("invocation", "").unwrap_or_default().into_iter().filter(|i| i["run"] == json!(run)).collect();
        rows.sort_by(|a, b| a["created"].as_f64().partial_cmp(&b["created"].as_f64()).unwrap_or(std::cmp::Ordering::Equal));
        json!(rows)
    }

    /// The result object of an invocation, for operators (`GET /api/invocations/{i}/result`).
    pub fn invocation_result(&self, id: &str) -> Result<Value, Refused> {
        let inv = self.invocation(id).ok_or_else(|| refused(404, format!("no invocation {id}")))?;
        let reference = inv["result_ref"].as_str().ok_or_else(|| refused(404, "no result yet"))?;
        let bytes = self.files.get("objects", reference).map_err(|_| refused(404, "the result object is missing"))?;
        serde_json::from_slice(&bytes).map_err(|e| refused(500, e.to_string()))
    }

    // ---- artifacts by reference ----------------------------------------------------------
    pub fn publish(&self, a: &Attempt, body: &Value) -> Result<Value, Refused> {
        let operation = op_of(body)?;
        if let Some(answer) = a.state.lock().unwrap().responses.get(&operation).cloned() {
            return Ok(answer);
        }
        let kind = body.get("kind").and_then(Value::as_str).filter(|k| !k.is_empty()).ok_or_else(|| refused(400, "'kind' names the artifact"))?;
        let sha = body.get("sha256").and_then(Value::as_str).unwrap_or("");
        let Some(reference) = body.get("ref").and_then(Value::as_str) else {
            // First phase: where the bytes go. Artifacts are content-addressed and create-only.
            if sha.len() != 64 || !sha.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err(refused(400, "'sha256' (64 hex digits) addresses the artifact's bytes"));
            }
            let reference = format!("artifacts/{}", sha.to_ascii_lowercase());
            let write = self.files.object_grant("objects", &reference, "write", now() + 600.0).map_err(|e| refused(500, e))?;
            return Ok(json!({"ref": reference, "write": write}));
        };
        if !reference.starts_with("artifacts/") || reference != format!("artifacts/{}", sha.to_ascii_lowercase()) {
            return Err(refused(400, "'ref' is artifacts/<sha256> of the artifact's bytes"));
        }
        let mut state = a.state.lock().unwrap();
        let n = state.published.len();
        state.published.insert(kind.into(), json!({"ref": reference, "sha256": body.get("sha256"), "summary": body.get("summary").cloned().unwrap_or(json!({})), "step": a.record.step, "n": n}));
        let answer = json!({"staged": kind});
        state.responses.insert(operation, answer.clone());
        Ok(answer)
    }

    pub fn artifact_for(&self, a: &Attempt, kind: &str, by: Option<&str>) -> Result<Value, Refused> {
        let tree = self.store.tree(root_of(&a.record.id)).map_err(|e| refused(500, e.to_string()))?;
        let found: Vec<&Record> = tree
            .iter()
            .filter(|r| r.published.contains_key(kind))
            .filter(|r| by.is_none_or(|b| r.name.as_deref() == Some(b) || r.id == b || a.record.children.get(b).and_then(Value::as_str) == Some(r.id.as_str())))
            .collect();
        match found.as_slice() {
            [one] => {
                let mut reference = one.published[kind].clone();
                if let Some(r) = reference["ref"].as_str() {
                    reference["read"] = self.files.object_grant("objects", r, "read", now() + 600.0).unwrap_or(Value::Null);
                }
                reference["agent"] = json!(one.id);
                Ok(reference)
            }
            [] => Err(refused(404, format!("no agent of this run published {kind}"))),
            many => Err(refused(409, format!("{kind} is published by {:?}; give by=", many.iter().map(|r| &r.id).collect::<Vec<_>>()))),
        }
    }

    pub fn artifacts_of(&self, run: &str) -> Value {
        let mut rows = vec![];
        for r in self.store.tree(run).unwrap_or_default() {
            for (kind, reference) in &r.published {
                let mut row: Map<String, Value> = reference.as_object().cloned().unwrap_or_default();
                row.insert("kind".into(), json!(kind));
                row.insert("agent".into(), json!(r.id));
                rows.push(Value::Object(row));
            }
        }
        json!(rows)
    }
}
