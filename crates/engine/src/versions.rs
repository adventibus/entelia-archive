//! Versions and version ranges: the same rules as `entelia/runtime/versions.py`; both run
//! `tests/protocol/cases/versions.json`.

use std::cmp::Ordering;

type Version = (u64, u64, u64, Option<String>);

pub fn parse(version: &str) -> Result<Version, String> {
    let text = version.trim();
    let text = text.strip_prefix('v').unwrap_or(text);
    let (core, pre) = match text.split_once('-') {
        Some((core, pre)) if !pre.is_empty() => (core, Some(pre.to_string())),
        Some(_) => return Err(format!("{version:?} is not a version")),
        None => (text, None),
    };
    let parts: Vec<&str> = core.split('.').collect();
    if parts.is_empty() || parts.len() > 3 || parts.iter().any(|p| p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit())) {
        return Err(format!("{version:?} is not a version (MAJOR[.MINOR[.PATCH]][-PRE])"));
    }
    let n = |i: usize| parts.get(i).map(|p| p.parse::<u64>().unwrap_or(0)).unwrap_or(0);
    Ok((n(0), n(1), n(2), pre))
}

pub fn compare(a: &str, b: &str) -> Result<Ordering, String> {
    let (x, y) = (parse(a)?, parse(b)?);
    let core = (x.0, x.1, x.2).cmp(&(y.0, y.1, y.2));
    if core != Ordering::Equal {
        return Ok(core);
    }
    Ok(match (&x.3, &y.3) {
        (None, None) => Ordering::Equal,
        (None, Some(_)) => Ordering::Greater,
        (Some(_), None) => Ordering::Less,
        (Some(p), Some(q)) => p.cmp(q),
    })
}

fn clauses(spec: &str) -> Result<Vec<(String, String)>, String> {
    let mut found = vec![];
    for part in spec.split(',') {
        let part = part.trim();
        if part.is_empty() || part == "*" {
            continue;
        }
        let ops = [">=", "<=", "==", "!=", ">", "<", "=", "^", "~"];
        let op = ops.iter().find(|op| part.starts_with(**op)).copied().unwrap_or("==");
        let version = part.strip_prefix(op).unwrap_or(part).trim().to_string();
        let (major, minor, _, _) = parse(&version)?;
        match op {
            "^" => {
                let upper = if major > 0 { format!("{}.0.0", major + 1) } else { format!("0.{}.0", minor + 1) };
                found.push((">=".into(), version));
                found.push(("<".into(), upper));
            }
            "~" => {
                found.push((">=".into(), version));
                found.push(("<".into(), format!("{major}.{}.0", minor + 1)));
            }
            "=" => found.push(("==".into(), version)),
            op => found.push((op.into(), version)),
        }
    }
    Ok(found)
}

pub fn matches(version: &str, spec: &str) -> Result<bool, String> {
    for (op, bound) in clauses(spec)? {
        let c = compare(version, &bound)?;
        let ok = match op.as_str() {
            ">=" => c != Ordering::Less,
            "<=" => c != Ordering::Greater,
            ">" => c == Ordering::Greater,
            "<" => c == Ordering::Less,
            "==" => c == Ordering::Equal,
            _ => c != Ordering::Equal,
        };
        if !ok {
            return Ok(false);
        }
    }
    Ok(true)
}

#[cfg(test)]
mod tests {
    #[test]
    fn the_shared_cases_hold() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../tests/conformance/cases/versions.json");
        let cases: Vec<(String, String, bool)> = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        for (version, spec, expected) in cases {
            assert_eq!(super::matches(&version, &spec).unwrap(), expected, "{version} in {spec:?}");
        }
    }
}
