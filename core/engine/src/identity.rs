//! Identity (protocol §11): named API tokens with scopes (`read` < `control` < `admin`) and an
//! optional run prefix, and worker tokens allowed to register some names. Only a token's hash is
//! stored. With no token at all, the engine serves loopback callers only, as an operator.

use crate::core::*;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

#[derive(Clone, Debug)]
pub struct Principal {
    pub name: String,
    pub scopes: Vec<String>,
    pub prefix: Option<String>,
    /// For worker tokens: the names it may register (None: all).
    pub registers: Option<Vec<String>>,
    pub worker: bool,
}

impl Principal {
    pub fn operator() -> Principal {
        Principal { name: "operator".into(), scopes: vec!["admin".into()], prefix: None, registers: None, worker: true }
    }

    pub fn allows(&self, scope: &str) -> bool {
        let rank = |s: &str| match s {
            "read" => 1,
            "control" => 2,
            "admin" => 3,
            _ => 0,
        };
        if scope == "worker" {
            return self.worker || self.scopes.iter().any(|s| s == "admin");
        }
        self.scopes.iter().any(|s| rank(s) >= rank(scope))
    }

    pub fn owns(&self, run: &str) -> bool {
        self.prefix.as_ref().is_none_or(|p| run.starts_with(p.as_str()))
    }
}

/// `name` matches `pattern` (`*` is any run of characters).
pub fn matches(pattern: &str, name: &str) -> bool {
    if !pattern.contains('*') {
        return pattern == name;
    }
    let parts: Vec<&str> = pattern.split('*').collect();
    let mut rest = name;
    for (i, part) in parts.iter().enumerate() {
        if i == 0 {
            let Some(after) = rest.strip_prefix(part) else { return false };
            rest = after;
        } else if i == parts.len() - 1 {
            return rest.ends_with(part);
        } else {
            let Some(at) = rest.find(part) else { return false };
            rest = &rest[at + part.len()..];
        }
    }
    rest.is_empty()
}

pub fn hash(secret: &str) -> String {
    hex::encode(Sha256::digest(secret.as_bytes()))
}

impl Engine {
    pub fn tokens_exist(&self) -> bool {
        !self.store.docs("token", "").unwrap_or_default().iter().all(|t| t["revoked"].as_bool().unwrap_or(false))
    }

    pub fn principal_for(&self, secret: &str) -> Option<Principal> {
        let h = hash(secret);
        self.store.docs("token", "").unwrap_or_default().into_iter().find(|t| t["hash"] == json!(h) && !t["revoked"].as_bool().unwrap_or(false)).map(|t| Principal {
            name: t["name"].as_str().unwrap_or("").into(),
            scopes: strings(t.get("scopes")),
            prefix: t["prefix"].as_str().map(String::from),
            registers: t.get("registers").filter(|v| v.is_array()).map(|v| strings(Some(v))),
            worker: t["worker"].as_bool().unwrap_or(false),
        })
    }

    /// Create a token; the secret is returned once and never stored.
    pub fn add_token(&self, body: &Value) -> Result<Value, Refused> {
        let name = body.get("name").and_then(Value::as_str).filter(|n| !n.is_empty()).ok_or_else(|| refused(400, "a token has a name"))?;
        let scopes = strings(body.get("scopes"));
        let worker = body.get("worker").and_then(Value::as_bool).unwrap_or(false);
        if scopes.is_empty() && !worker {
            return Err(refused(400, "a token has scopes (read, control, admin) or is a worker token"));
        }
        if scopes.iter().any(|s| !["read", "control", "admin"].contains(&s.as_str())) {
            return Err(refused(400, "scopes are read, control and admin"));
        }
        let secret = body.get("secret").and_then(Value::as_str).map(String::from).unwrap_or_else(|| format!("ent_{}", token()));
        let record = json!({"name": name, "hash": hash(&secret), "scopes": scopes, "worker": worker,
                            "prefix": body.get("prefix").cloned().unwrap_or(Value::Null),
                            "registers": body.get("registers").cloned().unwrap_or(Value::Null),
                            "created": now(), "revoked": false});
        self.store.put_doc("token", name, &record).map_err(|e| refused(500, e.to_string()))?;
        Ok(json!({"name": name, "token": secret, "scopes": record["scopes"], "worker": worker}))
    }

    pub fn tokens(&self) -> Value {
        json!(self
            .store
            .docs("token", "")
            .unwrap_or_default()
            .into_iter()
            .map(|mut t| {
                t.as_object_mut().map(|m| m.remove("hash"));
                t
            })
            .collect::<Vec<_>>())
    }

    pub fn revoke_token(&self, name: &str) -> Result<(), Refused> {
        let mut t = self.store.doc("token", name).ok().flatten().ok_or_else(|| refused(404, format!("no token {name}")))?;
        t["revoked"] = json!(true);
        self.store.put_doc("token", name, &t).map_err(|e| refused(500, e.to_string()))
    }
}
