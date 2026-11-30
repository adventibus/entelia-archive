//! Protocol primitives shared by every part of the SDK (docs/protocol.md): canonical JSON and
//! digests, operation ids, and reading and writing objects through the grants the engine hands out.
//!
//! A grant is how the engine gives a worker access to storage without passing the bytes through
//! itself. Its `method` says how to use it:
//!
//! - `path`: a folder or file on a filesystem this worker shares with the engine
//! - `s3-presigned`: one object, by a presigned URL (`url`)
//! - `s3-credentials`: a prefix of a bucket (`endpoint`, `bucket`, `region`, `prefix`), with this
//!   worker's own S3 credentials (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`)

use crate::Result;
use hmac::{Hmac, Mac};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// A new operation id: the engine answers a repeated operation with its first answer.
pub fn operation() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

pub(crate) fn uri_encode(s: &str) -> String {
    s.bytes().map(|b| if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) { (b as char).to_string() } else { format!("%{b:02X}") }).collect()
}

fn uri_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 3 <= bytes.len() {
            if let Ok(b) = u8::from_str_radix(&s[i + 1..i + 3], 16) {
                out.push(b);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ---- canonical JSON and digests --------------------------------------------------------------

/// Canonical JSON (RFC 8785, JCS): no whitespace, object keys sorted by their UTF-16 code units,
/// numbers as ECMAScript writes them (`1`, `0.5`, `1e-7`, `1e+21`) — the same bytes in every SDK.
pub fn canonical(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort_by_cached_key(|k| k.encode_utf16().collect::<Vec<u16>>());
            let parts: Vec<String> = keys.iter().map(|k| format!("{}:{}", Value::String((*k).clone()), canonical(&m[*k]))).collect();
            format!("{{{}}}", parts.join(","))
        }
        Value::Array(a) => format!("[{}]", a.iter().map(canonical).collect::<Vec<_>>().join(",")),
        Value::Number(n) => number(n),
        _ => v.to_string(),
    }
}

/// A JSON number as ECMAScript's `Number.prototype.toString` writes the double it denotes.
pub fn number(n: &serde_json::Number) -> String {
    const SAFE: f64 = 9007199254740992.0;
    if let Some(i) = n.as_i64() {
        if (i as f64).abs() < SAFE {
            return i.to_string();
        }
    }
    es_number(n.as_f64().unwrap_or(0.0))
}

fn es_number(f: f64) -> String {
    if f == 0.0 || !f.is_finite() {
        return "0".into();
    }
    if f < 0.0 {
        return format!("-{}", es_number(-f));
    }
    // the shortest digits that round-trip, and the exponent: f = 0.d1d2..dk × 10^n
    let sci = format!("{f:e}");
    let (mantissa, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let all: String = mantissa.chars().filter(|c| *c != '.').collect();
    let digits = match all.trim_end_matches('0') {
        "" => "0",
        d => d,
    };
    let k = digits.len() as i32;
    let n = exp.parse::<i32>().unwrap_or(0) + 1;
    if k <= n && n <= 21 {
        format!("{digits}{}", "0".repeat((n - k) as usize))
    } else if 0 < n && n <= 21 {
        format!("{}.{}", &digits[..n as usize], &digits[n as usize..])
    } else if -6 < n && n <= 0 {
        format!("0.{}{digits}", "0".repeat((-n) as usize))
    } else {
        let e = n - 1;
        let sign = if e < 0 { "-" } else { "+" };
        if k == 1 {
            format!("{digits}e{sign}{}", e.abs())
        } else {
            format!("{}.{}e{sign}{}", &digits[..1], &digits[1..], e.abs())
        }
    }
}

/// Hex SHA-256 of bytes.
pub fn sha256(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

/// Hex SHA-256 of a value's canonical JSON.
pub fn digest(value: &Value) -> String {
    sha256(canonical(value).as_bytes())
}

// ---- objects ---------------------------------------------------------------------------------

/// Write one granted object (`path` or `s3-presigned`).
pub async fn put_object(http: &reqwest::Client, grant: &Value, data: &[u8]) -> Result<()> {
    match grant["method"].as_str() {
        Some("path") => {
            let path = PathBuf::from(grant["path"].as_str().unwrap_or(""));
            if let Some(parent) = path.parent() {
                tokio::fs::create_dir_all(parent).await?;
            }
            let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
            let partial = path.with_file_name(format!(".{name}.{}", &operation()[..8]));
            tokio::fs::write(&partial, data).await?;
            tokio::fs::rename(&partial, &path).await?;
            Ok(())
        }
        Some("s3-presigned") => {
            let res = http.put(grant["url"].as_str().unwrap_or("")).body(data.to_vec()).send().await?;
            if !res.status().is_success() {
                return Err(format!("object write: {}", res.status()).into());
            }
            Ok(())
        }
        other => Err(format!("cannot write an object granted by {other:?}").into()),
    }
}

/// Read one granted object (`path` or `s3-presigned`).
pub async fn get_object(http: &reqwest::Client, grant: &Value) -> Result<Vec<u8>> {
    match grant["method"].as_str() {
        Some("path") => Ok(tokio::fs::read(grant["path"].as_str().unwrap_or("")).await?),
        Some("s3-presigned") => {
            let res = http.get(grant["url"].as_str().unwrap_or("")).send().await?;
            if !res.status().is_success() {
                return Err(format!("object read: {}", res.status()).into());
            }
            Ok(res.bytes().await?.to_vec())
        }
        other => Err(format!("cannot read an object granted by {other:?}").into()),
    }
}

// ---- S3 (Signature V4), for s3-credentials grants ---------------------------------------------

/// The UTC date (`YYYYMMDD`) and stamp (`YYYYMMDDTHHMMSSZ`) of a Unix time.
pub(crate) fn amz_date(secs: u64) -> (String, String) {
    let (days, rem) = ((secs / 86400) as i64, secs % 86400);
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    let day = format!("{y:04}{m:02}{d:02}");
    let stamp = format!("{day}T{:02}{:02}{:02}Z", rem / 3600, rem % 3600 / 60, rem % 60);
    (day, stamp)
}

/// SigV4 headers for an S3 request, from the environment's credentials (none: unsigned).
fn s3_headers(method: &str, url: &reqwest::Url, region: &str, body: &[u8]) -> Vec<(String, String)> {
    let (Ok(key_id), Ok(secret)) = (std::env::var("AWS_ACCESS_KEY_ID"), std::env::var("AWS_SECRET_ACCESS_KEY")) else {
        return vec![];
    };
    let payload = sha256(body);
    let (day, stamp) = amz_date(now() as u64);
    let host = match (url.host_str(), url.port()) {
        (Some(h), Some(p)) => format!("{h}:{p}"),
        (Some(h), None) => h.to_string(),
        _ => String::new(),
    };
    let mut headers: BTreeMap<String, String> = BTreeMap::new();
    headers.insert("host".into(), host);
    headers.insert("x-amz-content-sha256".into(), payload.clone());
    headers.insert("x-amz-date".into(), stamp.clone());
    if let Ok(token) = std::env::var("AWS_SESSION_TOKEN") {
        headers.insert("x-amz-security-token".into(), token);
    }
    let mut query: Vec<String> = url.query_pairs().map(|(k, v)| format!("{}={}", uri_encode(&k), uri_encode(&v))).collect();
    query.sort();
    let path: String = url.path().split('/').map(|p| uri_encode(&uri_decode(p))).collect::<Vec<_>>().join("/");
    let signed = headers.keys().cloned().collect::<Vec<_>>().join(";");
    let canonical_request =
        [method.to_string(), path, query.join("&"), headers.iter().map(|(k, v)| format!("{k}:{v}\n")).collect(), signed.clone(), payload].join("\n");
    let scope = format!("{day}/{region}/s3/aws4_request");
    let to_sign = format!("AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{}", sha256(canonical_request.as_bytes()));
    let hmac = |k: &[u8], m: &str| {
        let mut mac = Hmac::<Sha256>::new_from_slice(k).expect("any key length");
        mac.update(m.as_bytes());
        mac.finalize().into_bytes().to_vec()
    };
    let k = hmac(&hmac(&hmac(&hmac(format!("AWS4{secret}").as_bytes(), &day), region), "s3"), "aws4_request");
    let signature = hex::encode(hmac(&k, &to_sign));
    let mut out: Vec<(String, String)> = headers.into_iter().filter(|(k, _)| k != "host").collect();
    out.push(("authorization".into(), format!("AWS4-HMAC-SHA256 Credential={key_id}/{scope}, SignedHeaders={signed}, Signature={signature}")));
    out
}

// ---- workspaces ------------------------------------------------------------------------------

/// A granted workspace prefix: the files an effect may read (and write, with a write grant).
/// Paths are relative and use `/`.
#[derive(Clone, Debug)]
pub struct Workspace {
    pub grant: Value,
    pub id: String,
    pub access: String,
    http: reqwest::Client,
}

impl Workspace {
    /// A workspace from its grant (`path` or `s3-credentials`).
    pub fn new(grant: Value, http: reqwest::Client) -> Result<Workspace> {
        match grant["method"].as_str() {
            Some("path" | "s3-credentials") => {}
            other => return Err(format!("cannot use a workspace granted by {other:?}").into()),
        }
        Ok(Workspace {
            id: grant["workspace"].as_str().unwrap_or("").into(),
            access: grant["access"].as_str().unwrap_or("read").into(),
            grant,
            http,
        })
    }

    fn clean(path: &str) -> Result<String> {
        if path.is_empty() || path.starts_with('/') || path.split('/').any(|p| p.is_empty() || p == "..") {
            return Err(format!("{path:?} is not a relative path inside the workspace").into());
        }
        Ok(path.to_string())
    }

    fn writable(&self) -> Result<()> {
        if self.access != "write" {
            return Err("this workspace is granted for reading only".into());
        }
        Ok(())
    }

    /// The workspace folder (a `path` grant only).
    pub fn root(&self) -> Result<PathBuf> {
        match self.grant["method"].as_str() {
            Some("path") => Ok(PathBuf::from(self.grant["path"].as_str().unwrap_or(""))),
            _ => Err("this workspace is not on a shared filesystem".into()),
        }
    }

    fn prefix(&self) -> &str {
        self.grant["prefix"].as_str().unwrap_or("")
    }

    async fn s3(&self, method: &str, key: &str, body: Vec<u8>, query: &str) -> Result<reqwest::Response> {
        let encoded = key.split('/').map(uri_encode).collect::<Vec<_>>().join("/");
        let mut url =
            format!("{}/{}/{encoded}", self.grant["endpoint"].as_str().unwrap_or("").trim_end_matches('/'), self.grant["bucket"].as_str().unwrap_or(""));
        if !query.is_empty() {
            url = format!("{url}?{query}");
        }
        let parsed = reqwest::Url::parse(&url)?;
        let region = self.grant["region"].as_str().unwrap_or("us-east-1");
        let mut request = self.http.request(reqwest::Method::from_bytes(method.as_bytes())?, parsed.clone());
        for (k, v) in s3_headers(method, &parsed, region, &body) {
            request = request.header(k, v);
        }
        if method == "PUT" {
            request = request.body(body);
        }
        Ok(request.send().await?)
    }

    pub async fn read(&self, path: &str) -> Result<Vec<u8>> {
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            return Ok(tokio::fs::read(root.join(clean)).await?);
        }
        let res = self.s3("GET", &format!("{}{clean}", self.prefix()), vec![], "").await?;
        if !res.status().is_success() {
            return Err(format!("read {path}: {}", res.status()).into());
        }
        Ok(res.bytes().await?.to_vec())
    }

    pub async fn read_text(&self, path: &str) -> Result<String> {
        Ok(String::from_utf8_lossy(&self.read(path).await?).into_owned())
    }

    pub async fn write(&self, path: &str, data: impl AsRef<[u8]>) -> Result<()> {
        self.writable()?;
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            let target = root.join(clean);
            if let Some(parent) = target.parent() {
                tokio::fs::create_dir_all(parent).await?;
            }
            tokio::fs::write(target, data).await?;
            return Ok(());
        }
        let res = self.s3("PUT", &format!("{}{clean}", self.prefix()), data.as_ref().to_vec(), "").await?;
        if !res.status().is_success() {
            return Err(format!("write {path}: {}", res.status()).into());
        }
        Ok(())
    }

    pub async fn delete(&self, path: &str) -> Result<()> {
        self.writable()?;
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            return match tokio::fs::remove_file(root.join(clean)).await {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.into()),
                _ => Ok(()),
            };
        }
        let res = self.s3("DELETE", &format!("{}{clean}", self.prefix()), vec![], "").await?;
        if ![200, 204, 404].contains(&res.status().as_u16()) {
            return Err(format!("delete {path}: {}", res.status()).into());
        }
        Ok(())
    }

    pub async fn exists(&self, path: &str) -> Result<bool> {
        let clean = Self::clean(path)?;
        if let Ok(root) = self.root() {
            return Ok(tokio::fs::metadata(root.join(clean)).await.is_ok());
        }
        Ok(self.s3("HEAD", &format!("{}{clean}", self.prefix()), vec![], "").await?.status().as_u16() == 200)
    }

    /// Files under `prefix`, sorted, relative to the workspace.
    pub async fn list(&self, prefix: &str) -> Result<Vec<String>> {
        if let Ok(root) = self.root() {
            let mut found = vec![];
            let mut stack = vec![root.clone()];
            while let Some(dir) = stack.pop() {
                let Ok(mut entries) = tokio::fs::read_dir(&dir).await else { continue };
                while let Some(entry) = entries.next_entry().await? {
                    let path = entry.path();
                    if entry.file_type().await?.is_dir() {
                        stack.push(path);
                    } else if let Ok(rel) = path.strip_prefix(&root) {
                        let rel = rel.to_string_lossy().replace(std::path::MAIN_SEPARATOR, "/");
                        if rel.starts_with(prefix) {
                            found.push(rel);
                        }
                    }
                }
            }
            found.sort();
            return Ok(found);
        }
        let mut found: Vec<String> = vec![];
        let cut = self.prefix().len();
        let mut token = String::new();
        loop {
            let mut query = format!("list-type=2&prefix={}", uri_encode(&format!("{}{prefix}", self.prefix())));
            if !token.is_empty() {
                query = format!("{query}&continuation-token={}", uri_encode(&token));
            }
            let text = self.s3("GET", "", vec![], &query).await?.text().await?;
            found.extend(text.split("<Key>").skip(1).filter_map(|s| s.split("</Key>").next()).map(|k| k[cut.min(k.len())..].to_string()));
            token = text.split("<NextContinuationToken>").nth(1).and_then(|s| s.split("</NextContinuationToken>").next()).unwrap_or("").to_string();
            if token.is_empty() {
                found.sort();
                return Ok(found);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn canonical_json_matches_the_other_sdks() {
        assert_eq!(canonical(&json!({"b": [2.0, 0.5, "é"], "a": 1, "c": null})), r#"{"a":1,"b":[2,0.5,"é"],"c":null}"#);
    }

    #[test]
    fn dates_are_utc_civil_dates() {
        assert_eq!(amz_date(0), ("19700101".into(), "19700101T000000Z".into()));
        assert_eq!(amz_date(1_709_210_096), ("20240229".into(), "20240229T123456Z".into()));
    }
}
