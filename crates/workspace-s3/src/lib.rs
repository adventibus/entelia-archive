//! Workspaces on S3-compatible object storage (`workspace: {provider: s3, bucket, prefix?,
//! endpoint?, region?, verify_create_only?}`), the same keys as the Python `S3Workspace`:
//! workspace `w` keeps its file `p` at `<prefix>/<w>/<p>`, so either engine reads what the other
//! wrote.
//!
//! Requests are signed with AWS Signature Version 4 from `AWS_ACCESS_KEY_ID`,
//! `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` (never from the configuration, never logged),
//! path-style (`<endpoint>/<bucket>/<key>`). Create-only is a conditional write
//! (`If-None-Match: *`); a store that lets a second write of a key through, or more than one of
//! several racing writes, would overwrite published objects, so it is refused at open (a probe,
//! as the Python provider does).

use entelia_workspace::{clean, Workspace};
use hmac::{Hmac, Mac};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::io;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// How many times a create is sent again while the store reports a concurrent conditional write
/// of the same key (409), before the key is looked at.
const CONFLICT_RETRIES: u32 = 20;
/// Writers sent at once to one probe key when the store is checked.
/// How long a store that is still starting may take to accept the create-only check.
const VERIFY_PATIENCE: Duration = Duration::from_secs(60);
const RACERS: usize = 8;
const SETTINGS: [&str; 5] = ["bucket", "prefix", "endpoint", "region", "verify_create_only"];

pub struct S3 {
    endpoint: String,
    host: String,
    bucket: String,
    prefix: String,
    region: String,
    agent: ureq::Agent,
}

fn encode(text: &str, slash: bool) -> String {
    let mut out = String::new();
    for b in text.bytes() {
        if b.is_ascii_alphanumeric() || b"-_.~".contains(&b) || (slash && b == b'/') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn hmac(key: &[u8], data: &str) -> Vec<u8> {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("any key length");
    mac.update(data.as_bytes());
    mac.finalize().into_bytes().to_vec()
}

/// `YYYYMMDDTHHMMSSZ` for a time since the epoch (UTC).
fn amz_date(now: SystemTime) -> String {
    let secs = now.duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0) as i64;
    let (days, rest) = (secs.div_euclid(86_400), secs.rem_euclid(86_400));
    // civil from days (Howard Hinnant's algorithm)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + if month <= 2 { 1 } else { 0 };
    format!("{year:04}{month:02}{day:02}T{:02}{:02}{:02}Z", rest / 3600, rest % 3600 / 60, rest % 60)
}

fn xml_values<'a>(xml: &'a str, tag: &str) -> Vec<&'a str> {
    let (open, close) = (format!("<{tag}>"), format!("</{tag}>"));
    let mut found = vec![];
    let mut rest = xml;
    while let Some(start) = rest.find(&open) {
        let after = &rest[start + open.len()..];
        let Some(end) = after.find(&close) else { break };
        found.push(&after[..end]);
        rest = &after[end + close.len()..];
    }
    found
}

fn unescape(text: &str) -> String {
    text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", "\"").replace("&apos;", "'").replace("&amp;", "&")
}

enum Answer {
    Ok(Vec<u8>),
    Status(u16, String),
}

impl S3 {
    fn key(&self, workspace: &str, path: &str) -> io::Result<String> {
        let joined = clean(&format!("{workspace}/{path}")).map_err(io::Error::other)?;
        Ok(format!("{}{joined}", self.prefix))
    }

    fn request(&self, method: &str, key: &str, query: &[(&str, &str)], body: &[u8], extra: &[(&str, &str)]) -> io::Result<Answer> {
        let id = std::env::var("AWS_ACCESS_KEY_ID").map_err(|_| io::Error::other("AWS_ACCESS_KEY_ID is not set"))?;
        let secret = std::env::var("AWS_SECRET_ACCESS_KEY").map_err(|_| io::Error::other("AWS_SECRET_ACCESS_KEY is not set"))?;
        let token = std::env::var("AWS_SESSION_TOKEN").ok().filter(|t| !t.is_empty());
        let date = amz_date(SystemTime::now());
        let day = &date[..8];
        let payload = hex::encode(Sha256::digest(body));
        let uri = format!("/{}/{}", encode(&self.bucket, false), encode(key, true));
        let mut pairs: Vec<(String, String)> = query.iter().map(|(k, v)| (encode(k, false), encode(v, false))).collect();
        pairs.sort();
        let canonical_query = pairs.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("&");
        let mut headers = vec![
            ("host".to_string(), self.host.clone()),
            ("x-amz-content-sha256".to_string(), payload.clone()),
            ("x-amz-date".to_string(), date.clone()),
        ];
        if let Some(token) = &token {
            headers.push(("x-amz-security-token".into(), token.clone()));
        }
        headers.sort();
        let signed = headers.iter().map(|(k, _)| k.as_str()).collect::<Vec<_>>().join(";");
        let canonical = format!(
            "{method}\n{uri}\n{canonical_query}\n{}\n{signed}\n{payload}",
            headers.iter().map(|(k, v)| format!("{k}:{v}\n")).collect::<String>()
        );
        let scope = format!("{day}/{}/s3/aws4_request", self.region);
        let to_sign = format!("AWS4-HMAC-SHA256\n{date}\n{scope}\n{}", hex::encode(Sha256::digest(canonical.as_bytes())));
        let key_date = hmac(format!("AWS4{secret}").as_bytes(), day);
        let key_region = hmac(&key_date, &self.region);
        let key_service = hmac(&key_region, "s3");
        let key_signing = hmac(&key_service, "aws4_request");
        let signature = hex::encode(hmac(&key_signing, &to_sign));
        let authorization = format!("AWS4-HMAC-SHA256 Credential={id}/{scope}, SignedHeaders={signed}, Signature={signature}");
        let url = if canonical_query.is_empty() {
            format!("{}{uri}", self.endpoint)
        } else {
            format!("{}{uri}?{canonical_query}", self.endpoint)
        };
        let mut request = self.agent.request(method, &url).set("authorization", &authorization);
        for (k, v) in &headers {
            if k != "host" {
                request = request.set(k, v);
            }
        }
        for (k, v) in extra {
            request = request.set(k, v);
        }
        let answered = if body.is_empty() && method != "PUT" { request.call() } else { request.send_bytes(body) };
        match answered {
            Ok(response) => {
                let mut bytes = vec![];
                io::Read::read_to_end(&mut response.into_reader(), &mut bytes)?;
                Ok(Answer::Ok(bytes))
            }
            Err(ureq::Error::Status(code, response)) => Ok(Answer::Status(code, response.into_string().unwrap_or_default())),
            Err(e) => Err(io::Error::other(format!("S3 {method} {key}: {e}"))),
        }
    }

    /// A presigned URL (SigV4 in the query) for one object: what a worker uses without holding
    /// credentials.
    fn presign(&self, method: &str, key: &str, seconds: u64) -> io::Result<String> {
        let id = std::env::var("AWS_ACCESS_KEY_ID").map_err(|_| io::Error::other("AWS_ACCESS_KEY_ID is not set"))?;
        let secret = std::env::var("AWS_SECRET_ACCESS_KEY").map_err(|_| io::Error::other("AWS_SECRET_ACCESS_KEY is not set"))?;
        let date = amz_date(SystemTime::now());
        let day = &date[..8];
        let scope = format!("{day}/{}/s3/aws4_request", self.region);
        let uri = format!("/{}/{}", encode(&self.bucket, false), encode(key, true));
        let mut pairs = vec![
            ("X-Amz-Algorithm".to_string(), "AWS4-HMAC-SHA256".to_string()),
            ("X-Amz-Credential".to_string(), format!("{id}/{scope}")),
            ("X-Amz-Date".to_string(), date.clone()),
            ("X-Amz-Expires".to_string(), seconds.clamp(1, 604800).to_string()),
            ("X-Amz-SignedHeaders".to_string(), "host".to_string()),
        ];
        if let Some(token) = std::env::var("AWS_SESSION_TOKEN").ok().filter(|t| !t.is_empty()) {
            pairs.push(("X-Amz-Security-Token".into(), token));
        }
        let mut encoded: Vec<(String, String)> = pairs.iter().map(|(k, v)| (encode(k, false), encode(v, false))).collect();
        encoded.sort();
        let query = encoded.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("&");
        let canonical = format!("{method}\n{uri}\n{query}\nhost:{}\n\nhost\nUNSIGNED-PAYLOAD", self.host);
        let to_sign = format!("AWS4-HMAC-SHA256\n{date}\n{scope}\n{}", hex::encode(Sha256::digest(canonical.as_bytes())));
        let key_date = hmac(format!("AWS4{secret}").as_bytes(), day);
        let key_signing = hmac(&hmac(&hmac(&key_date, &self.region), "s3"), "aws4_request");
        let signature = hex::encode(hmac(&key_signing, &to_sign));
        Ok(format!("{}{uri}?{query}&X-Amz-Signature={signature}", self.endpoint))
    }

    fn remove(&self, key: &str) {
        let _ = self.request("DELETE", key, &[], &[], &[]);
    }

    fn create_key(&self, key: &str, data: &[u8]) -> io::Result<bool> {
        for _ in 0..CONFLICT_RETRIES {
            match self.request("PUT", key, &[], data, &[("if-none-match", "*")])? {
                Answer::Ok(_) => return Ok(true),
                Answer::Status(412, _) => return Ok(false),
                Answer::Status(409, _) => std::thread::sleep(Duration::from_millis(50)),
                Answer::Status(code, text) => return Err(io::Error::other(format!("S3 create {key}: {code} {text}"))),
            }
        }
        match self.request("HEAD", key, &[], &[], &[])? {
            Answer::Ok(_) => Ok(false),
            _ => Err(io::Error::other(format!("create {key}: the store kept reporting a conflicting write"))),
        }
    }

    /// Refuse a store whose create-only write lets a second write of one key through.
    /// The create-only check, tried again while the store answers with a server error or cannot
    /// be reached (an object store that is still starting), for up to `VERIFY_PATIENCE`.
    fn verify(&self) -> Result<(), String> {
        let deadline = std::time::Instant::now() + VERIFY_PATIENCE;
        loop {
            match self.verify_once() {
                Err(e) if e.contains(" cannot be used: ") && std::time::Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(500));
                }
                other => return other,
            }
        }
    }

    fn verify_once(&self) -> Result<(), String> {
        let where_ = format!("the object store at {} (bucket {})", self.endpoint, self.bucket);
        let probe = format!("{}.entelia/create-only-check/{}", self.prefix, uuid::Uuid::new_v4().simple());
        let racing = format!("{probe}-race");
        let checked = (|| -> io::Result<(bool, bool, usize)> {
            let first = self.create_key(&probe, b"1")?;
            let second = self.create_key(&probe, b"2")?;
            let won = std::thread::scope(|s| {
                let racers: Vec<_> = (0..RACERS).map(|i| {
                    let racing = racing.clone();
                    s.spawn(move || self.create_key(&racing, format!("{i}").as_bytes()))
                }).collect();
                racers.into_iter().map(|r| r.join().unwrap_or(Ok(false))).collect::<io::Result<Vec<bool>>>()
            })?;
            Ok((first, second, won.iter().filter(|w| **w).count()))
        })();
        self.remove(&probe);
        self.remove(&racing);
        let (first, second, won) = checked.map_err(|e| format!("{where_} cannot be used: {e}"))?;
        if !first || second {
            return Err(format!("{where_} does not honour create-only writes (If-None-Match: *): a published object could be overwritten, so it cannot hold workspaces"));
        }
        if won != 1 {
            return Err(format!("{where_} lets racing create-only writes all succeed ({won} of {RACERS}): a published object could be overwritten"));
        }
        Ok(())
    }
}

impl Workspace for S3 {
    fn get(&self, workspace: &str, path: &str) -> io::Result<Vec<u8>> {
        let key = self.key(workspace, path)?;
        match self.request("GET", &key, &[], &[], &[])? {
            Answer::Ok(bytes) => Ok(bytes),
            Answer::Status(404, _) => Err(io::Error::new(io::ErrorKind::NotFound, path.to_string())),
            Answer::Status(code, text) => Err(io::Error::other(format!("S3 get {key}: {code} {text}"))),
        }
    }

    fn put(&self, workspace: &str, path: &str, data: &[u8]) -> io::Result<()> {
        let key = self.key(workspace, path)?;
        match self.request("PUT", &key, &[], data, &[])? {
            Answer::Ok(_) => Ok(()),
            Answer::Status(code, text) => Err(io::Error::other(format!("S3 put {key}: {code} {text}"))),
        }
    }

    fn create(&self, workspace: &str, path: &str, data: &[u8]) -> io::Result<bool> {
        self.create_key(&self.key(workspace, path)?, data)
    }

    fn exists(&self, workspace: &str, path: &str) -> bool {
        let Ok(key) = self.key(workspace, path) else { return false };
        matches!(self.request("HEAD", &key, &[], &[], &[]), Ok(Answer::Ok(_)))
    }

    fn list(&self, workspace: &str, prefix: &str) -> Vec<String> {
        let start = prefix.trim_matches('/');
        let Ok(folder) = (if start.is_empty() { clean(workspace).map(|w| format!("{w}/")) } else { clean(&format!("{workspace}/{start}")).map(|p| format!("{p}/")) }) else {
            return vec![];
        };
        let base = format!("{}{}/", self.prefix, clean(workspace).unwrap_or_default());
        let wanted = format!("{}{folder}", self.prefix);
        let mut found = vec![];
        let mut token: Option<String> = None;
        loop {
            let mut query = vec![("list-type", "2"), ("prefix", wanted.as_str())];
            if let Some(t) = &token {
                query.push(("continuation-token", t.as_str()));
            }
            let Ok(Answer::Ok(bytes)) = self.request("GET", "", &query, &[], &[]) else { return found };
            let xml = String::from_utf8_lossy(&bytes).to_string();
            for contents in xml_values(&xml, "Contents") {
                if let Some(key) = xml_values(contents, "Key").first() {
                    let key = unescape(key);
                    if let Some(rel) = key.strip_prefix(&base) {
                        found.push(rel.to_string());
                    }
                }
            }
            let truncated = xml_values(&xml, "IsTruncated").first().is_some_and(|t| *t == "true");
            token = xml_values(&xml, "NextContinuationToken").first().map(|t| unescape(t));
            if !truncated || token.is_none() {
                break;
            }
        }
        found.sort();
        found
    }

    fn methods(&self) -> Vec<&'static str> {
        vec!["s3-credentials", "s3-presigned"]
    }
    fn grant(&self, area: &str, prefix: &str, access: &str, expires: f64, method: Option<&str>) -> Result<Value, String> {
        match method.unwrap_or("s3-credentials") {
            "s3-credentials" => {
                let key = self.key(area, prefix).map_err(|e| e.to_string())?;
                Ok(serde_json::json!({"method": "s3-credentials", "endpoint": self.endpoint, "bucket": self.bucket,
                    "region": self.region, "prefix": format!("{key}/"), "access": access, "expires": expires}))
            }
            other => Err(format!("this workspace provider grants a prefix by `s3-credentials` only, not {other:?}")),
        }
    }
    fn object_grant(&self, area: &str, path: &str, access: &str, expires: f64) -> Result<Value, String> {
        let key = self.key(area, path).map_err(|e| e.to_string())?;
        let seconds = (expires - SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)).max(1.0) as u64;
        let method = if access == "write" { "PUT" } else { "GET" };
        let url = self.presign(method, &key, seconds).map_err(|e| e.to_string())?;
        Ok(serde_json::json!({"method": "s3-presigned", "url": url, "http_method": method, "access": access, "expires": expires}))
    }
    fn describe(&self) -> String {
        format!("s3 {} bucket {}", self.endpoint, self.bucket)
    }
}

/// `workspace: {provider: s3, bucket, prefix?, endpoint?, region?, verify_create_only?}`.
pub fn factory(settings: &Map<String, Value>, _base: &Path) -> Result<Box<dyn Workspace>, String> {
    if let Some(unknown) = settings.keys().find(|k| !SETTINGS.contains(&k.as_str())) {
        return Err(format!("unknown setting {unknown:?}; known: {SETTINGS:?}"));
    }
    let text = |k: &str| settings.get(k).and_then(Value::as_str).filter(|s| !s.is_empty()).map(String::from);
    let bucket = text("bucket").ok_or("bucket is required")?;
    let region = text("region").or_else(|| std::env::var("AWS_REGION").ok()).unwrap_or_else(|| "us-east-1".into());
    let endpoint = text("endpoint").unwrap_or_else(|| format!("https://s3.{region}.amazonaws.com"));
    let endpoint = endpoint.trim_end_matches('/').to_string();
    let host = endpoint.split("://").nth(1).unwrap_or(&endpoint).split('/').next().unwrap_or("").to_string();
    let prefix = text("prefix").map(|p| clean(&p).map(|c| format!("{c}/"))).transpose()?.unwrap_or_default();
    let store = S3 {
        endpoint,
        host,
        bucket,
        prefix,
        region,
        agent: ureq::AgentBuilder::new().timeout(Duration::from_secs(60)).build(),
    };
    if settings.get("verify_create_only").and_then(Value::as_bool).unwrap_or(true) {
        store.verify()?;
    }
    Ok(Box::new(store))
}

#[cfg(test)]
mod tests {
    #[test]
    fn dates_and_encoding() {
        let t = std::time::UNIX_EPOCH + std::time::Duration::from_secs(1_700_000_000);
        assert_eq!(super::amz_date(t), "20231114T221320Z");
        assert_eq!(super::encode("a b/c~", true), "a%20b/c~");
        assert_eq!(super::encode("a/b", false), "a%2Fb");
    }
}
