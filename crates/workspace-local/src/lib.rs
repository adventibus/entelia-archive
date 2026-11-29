//! Workspaces in a local folder: `<root>/<workspace id>/<path>`, the same layout as the Python
//! engine's `LocalWorkspace`, so either engine reads the files the other wrote. Paths are
//! relative and clean; a path that would leave the workspace is refused.

use std::io::Write;
use std::path::{Path, PathBuf};

#[derive(Clone)]
pub struct Workspaces {
    root: PathBuf,
}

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

impl Workspaces {
    pub fn new(root: &Path) -> Workspaces {
        Workspaces { root: root.to_path_buf() }
    }

    fn path(&self, workspace: &str, relative: &str) -> Result<PathBuf, String> {
        let workspace = clean(workspace)?;
        let relative = clean(relative)?;
        Ok(self.root.join(workspace).join(relative))
    }

    pub fn get(&self, workspace: &str, relative: &str) -> std::io::Result<Vec<u8>> {
        let path = self.path(workspace, relative).map_err(std::io::Error::other)?;
        if std::fs::symlink_metadata(&path).map(|m| m.file_type().is_symlink()).unwrap_or(false) {
            return Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "a link"));
        }
        std::fs::read(path)
    }

    pub fn put(&self, workspace: &str, relative: &str, data: &[u8]) -> std::io::Result<()> {
        let path = self.path(workspace, relative).map_err(std::io::Error::other)?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let tmp = path.with_file_name(format!(
            ".{}.{}.tmp",
            path.file_name().and_then(|n| n.to_str()).unwrap_or("file"),
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::write(&tmp, data)?;
        std::fs::rename(&tmp, &path)
    }

    /// Create-only: false when the file exists.
    pub fn create(&self, workspace: &str, relative: &str, data: &[u8]) -> std::io::Result<bool> {
        let path = self.path(workspace, relative).map_err(std::io::Error::other)?;
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(mut file) => {
                file.write_all(data)?;
                file.sync_all()?;
                Ok(true)
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Ok(false),
            Err(e) => Err(e),
        }
    }

    pub fn exists(&self, workspace: &str, relative: &str) -> bool {
        self.path(workspace, relative).map(|p| p.is_file()).unwrap_or(false)
    }

    /// Files under the folder `prefix` (every file when empty), as workspace paths, sorted.
    pub fn list(&self, workspace: &str, prefix: &str) -> Vec<String> {
        let Ok(base) = clean(workspace).map(|w| self.root.join(w)) else { return vec![] };
        let start = prefix.trim_matches('/');
        let folder = if start.is_empty() {
            base.clone()
        } else {
            match clean(start) {
                Ok(p) => base.join(p),
                Err(_) => return vec![],
            }
        };
        let mut found = vec![];
        let mut stack = vec![folder];
        while let Some(dir) = stack.pop() {
            let Ok(entries) = std::fs::read_dir(&dir) else { continue };
            for entry in entries.flatten() {
                let path = entry.path();
                let Ok(kind) = entry.file_type() else { continue };
                if kind.is_dir() {
                    stack.push(path);
                } else if kind.is_file() {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if name.starts_with('.') && name.ends_with(".tmp") {
                        continue;
                    }
                    if let Ok(rel) = path.strip_prefix(&base) {
                        found.push(rel.to_string_lossy().replace('\\', "/"));
                    }
                }
            }
        }
        found.sort();
        found
    }
}
