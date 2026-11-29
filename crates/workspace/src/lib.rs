//! The workspace port: files under a workspace id. The engine reads and writes workspaces only
//! through it; a provider crate (`entelia-workspace-fs`, `entelia-workspace-s3`, ...)
//! implements it and offers a factory the distribution registers under a name
//! (`workspace: {provider: <name>, ...}`).

use serde_json::{Map, Value};
use std::io;
use std::path::Path;

/// A relative path with `.` removed; `..` that would leave the workspace is refused.
pub fn clean(path: &str) -> Result<String, String> {
    let mut parts: Vec<&str> = vec![];
    for part in path.trim_start_matches('/').split('/') {
        match part {
            "" | "." => {}
            ".." => {
                if parts.pop().is_none() {
                    return Err(format!("{path:?} is not a path inside the workspace"));
                }
            }
            p => parts.push(p),
        }
    }
    if parts.is_empty() {
        return Err(format!("{path:?} is not a path inside the workspace"));
    }
    Ok(parts.join("/"))
}

pub trait Workspace: Send + Sync {
    fn get(&self, workspace: &str, path: &str) -> io::Result<Vec<u8>>;
    fn put(&self, workspace: &str, path: &str, data: &[u8]) -> io::Result<()>;
    /// Create-only: false when the file exists (never overwrites, even when two race).
    fn create(&self, workspace: &str, path: &str, data: &[u8]) -> io::Result<bool>;
    fn exists(&self, workspace: &str, path: &str) -> bool;
    /// Files under the folder `prefix` (every file when empty), as workspace paths, sorted.
    fn list(&self, workspace: &str, prefix: &str) -> Vec<String>;
    /// For the startup line: which workspace provider this is.
    fn describe(&self) -> String;
    /// The access methods this provider can grant (`path`, `mount`, `s3-credentials`,
    /// `s3-presigned`).
    fn methods(&self) -> Vec<&'static str>;
    /// Access to everything under `<area>/<prefix>` for a worker, by `method` (the provider's
    /// default when None). An unsupported method is an error, never a silent fallback.
    fn grant(&self, area: &str, prefix: &str, access: &str, expires: f64, method: Option<&str>) -> Result<Value, String>;
    /// Access to one object (`<area>/<path>`): read or write, until `expires`.
    fn object_grant(&self, area: &str, path: &str, access: &str, expires: f64) -> Result<Value, String>;
}

/// A provider's factory: its configuration section (without `provider`) and the folder
/// relative paths resolve against.
pub type WorkspaceFactory = fn(&Map<String, Value>, &Path) -> Result<Box<dyn Workspace>, String>;
