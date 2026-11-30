//! Workspaces (protocol §10): records, ownership and explicit grants. The engine decides who may
//! use a workspace and asks the provider for scoped access; it does not carry file contents,
//! except for the operators' read-only browsing route.

use crate::core::*;
use serde_json::{json, Value};

impl Engine {
    /// The workspace a new run works in: its own (`ws-<run>`), or a named one that exists.
    pub fn workspace_for_run(&self, run: &str, given: Option<&str>) -> Result<(String, String), Refused> {
        match given {
            Some(id) => {
                let ws = self.store.doc("workspace", id).ok().flatten().ok_or_else(|| refused(404, format!("no workspace {id}")))?;
                let access = if ws["owner"].is_null() {
                    "write".to_string()
                } else {
                    self.store
                        .doc("grant", &format!("{id}|{run}"))
                        .ok()
                        .flatten()
                        .and_then(|g| g["access"].as_str().map(String::from))
                        .unwrap_or_else(|| "write".into())
                };
                Ok((id.to_string(), access))
            }
            None => {
                let id = format!("ws-{run}");
                self.create_workspace(&json!({"id": id, "owner": run}))?;
                Ok((id, "write".into()))
            }
        }
    }

    pub fn create_workspace(&self, body: &Value) -> Result<Value, Refused> {
        let id = body.get("id").and_then(Value::as_str).map(String::from).unwrap_or_else(|| format!("ws-{}", &short_id()[..8]));
        entelia_workspace::clean(&id).map_err(|e| refused(400, e))?;
        if id.contains('/') {
            return Err(refused(400, "a workspace id has no '/'"));
        }
        let record = json!({"id": id, "owner": body.get("owner").cloned().unwrap_or(Value::Null),
                            "provider": self.workspace_kind, "retention": body.get("retention").cloned().unwrap_or(json!("keep")),
                            "created": now()});
        if self.store.doc("workspace", &id).ok().flatten().is_none() {
            self.store.put_doc("workspace", &id, &record).map_err(|e| refused(500, e.to_string()))?;
            self.files.grant("workspaces", &format!("{id}/files"), "write", now() + 1.0, None).ok();
        }
        Ok(record)
    }

    pub fn workspaces(&self) -> Value {
        json!(self
            .store
            .docs("workspace", "")
            .unwrap_or_default()
            .into_iter()
            .map(|mut w| {
                let id = w["id"].as_str().unwrap_or("").to_string();
                w["grants"] = json!(self.store.docs("grant", &format!("{id}|")).unwrap_or_default());
                w
            })
            .collect::<Vec<_>>())
    }

    pub fn grant_workspace(&self, id: &str, body: &Value, by: &str) -> Result<Value, Refused> {
        self.store.doc("workspace", id).ok().flatten().ok_or_else(|| refused(404, format!("no workspace {id}")))?;
        let run = body.get("run").and_then(Value::as_str).ok_or_else(|| refused(400, "'run' is the run the workspace is shared with"))?;
        let access = body.get("access").and_then(Value::as_str).unwrap_or("read");
        if !["read", "write"].contains(&access) {
            return Err(refused(400, "access is read or write"));
        }
        let grant = json!({"workspace": id, "run": run, "access": access, "granted_by": by, "created": now()});
        self.store.put_doc("grant", &format!("{id}|{run}"), &grant).map_err(|e| refused(500, e.to_string()))?;
        Ok(grant)
    }

    pub fn revoke_grant(&self, id: &str, run: &str) -> Result<(), Refused> {
        self.store.delete_doc("grant", &format!("{id}|{run}")).map_err(|e| refused(500, e.to_string()))
    }

    pub fn workspace_files(&self, id: &str, prefix: &str) -> Result<Value, Refused> {
        self.store.doc("workspace", id).ok().flatten().ok_or_else(|| refused(404, format!("no workspace {id}")))?;
        if prefix.split('/').any(|p| p == "..") {
            return Err(refused(403, "that path leaves the workspace"));
        }
        let base = format!("{id}/files");
        let folder = if prefix.trim_matches('/').is_empty() { base.clone() } else { format!("{base}/{}", prefix.trim_matches('/')) };
        let found: Vec<String> = self
            .files
            .list("workspaces", &folder)
            .into_iter()
            .filter_map(|p| p.strip_prefix(&format!("{base}/")).map(String::from))
            .collect();
        Ok(json!(found))
    }

    pub fn workspace_file(&self, id: &str, path: &str) -> Result<Vec<u8>, Refused> {
        self.store.doc("workspace", id).ok().flatten().ok_or_else(|| refused(404, format!("no workspace {id}")))?;
        let path = entelia_workspace::clean(path).map_err(|e| refused(403, e))?;
        self.files.get("workspaces", &format!("{id}/files/{path}")).map_err(|_| refused(404, "no such file"))
    }
}
