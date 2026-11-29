"""Protocol 2 primitives shared by every part of the SDK (docs/protocol.md): canonical digests,
invocation tokens, and reading and writing objects through the grants the engine hands out.

A grant is how the engine gives a worker access to storage without passing the bytes through
itself. Its `method` says how to use it:

    path            a folder or file on a filesystem this worker shares with the engine
    s3-presigned    one object, by a presigned URL (`url`, `http_method`)
    s3-credentials  a prefix of a bucket (`endpoint`, `bucket`, `region`, `prefix`), with this
                    worker's own S3 credentials (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY)
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import os
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

PROTOCOL = "2"
SDK = "entelia-python"
CREDENTIAL = "x-entelia-credential"
SESSION = "x-entelia-session"


def _plain(value: Any) -> Any:
    """Integral floats as integers: `2.0` and `2` are one number in every language's JSON."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


def canonical(value: Any) -> bytes:
    """The canonical JSON of a value (the same bytes in every SDK): sorted keys, no whitespace,
    UTF-8, integral numbers without a fraction."""
    return json.dumps(
        _plain(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def digest(value: Any) -> str:
    """The digest of an effect's arguments: hex SHA-256 of their canonical JSON."""
    return hashlib.sha256(canonical(value)).hexdigest()


def operation() -> str:
    """A new operation id: the engine answers a repeated operation with its first answer."""
    return uuid.uuid4().hex


class TokenError(PermissionError):
    """An invocation token is forged, altered or expired."""


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_token(key: str, token: str, *, now: float | None = None) -> dict[str, Any]:
    """The claims of an invocation token signed by the engine (HMAC-SHA256 with `key`)."""
    try:
        body, signature = token.split(".", 1)
    except ValueError as exc:
        raise TokenError("not a token") from exc
    expected = hmac.new(key.encode(), body.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _unb64(signature)):
        raise TokenError("the token's signature does not hold")
    claims = json.loads(_unb64(body))
    if claims.get("exp", 0) < (now or time.time()):
        raise TokenError("the token has expired")
    return claims


# ---- S3 (Signature V4), for s3-credentials grants -----------------------------------------


def _s3_headers(method: str, url: str, region: str, body: bytes) -> dict[str, str]:
    """SigV4 headers for a request, from the environment's credentials (none: unsigned)."""
    key_id = os.environ.get("AWS_ACCESS_KEY_ID")
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY")
    payload = hashlib.sha256(body).hexdigest()
    if not key_id or not secret:
        return {}
    parts = urlsplit(url)
    stamp = datetime.datetime.now(datetime.UTC)
    amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
    day = stamp.strftime("%Y%m%d")
    headers = {"host": parts.netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    token = os.environ.get("AWS_SESSION_TOKEN")
    if token:
        headers["x-amz-security-token"] = token
    query = "&".join(
        sorted(
            f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}"
            for k, _, v in (p.partition("=") for p in parts.query.split("&") if p)
        )
    )
    names = sorted(headers)
    canonical_request = "\n".join(
        [
            method,
            quote(parts.path or "/", safe="/-_.~"),
            query,
            "".join(f"{n}:{headers[n]}\n" for n in names),
            ";".join(names),
            payload,
        ]
    )
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )

    def sign(k: bytes, msg: str) -> bytes:
        return hmac.new(k, msg.encode(), hashlib.sha256).digest()

    k = sign(sign(sign(sign(("AWS4" + secret).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    headers.pop("host")
    return headers


def _s3(method: str, grant: dict[str, Any], key: str, body: bytes = b"", query: str = ""):
    url = f"{grant['endpoint'].rstrip('/')}/{grant['bucket']}/{quote(key, safe='/-_.~')}"
    if query:
        url += "?" + query
    region = grant.get("region") or "us-east-1"
    headers = _s3_headers(method, url, region, body)
    return httpx.request(method, url, content=body or None, headers=headers, timeout=60)


# ---- objects ---------------------------------------------------------------------------------


def put_object(grant: dict[str, Any], data: bytes) -> None:
    """Write one granted object."""
    method = grant.get("method")
    if method == "path":
        target = Path(grant["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}")
        partial.write_bytes(data)
        partial.replace(target)
    elif method == "s3-presigned":
        httpx.put(grant["url"], content=data, timeout=60).raise_for_status()
    else:
        raise ValueError(f"cannot write an object granted by {method!r}")


def get_object(grant: dict[str, Any]) -> bytes:
    """Read one granted object."""
    method = grant.get("method")
    if method == "path":
        return Path(grant["path"]).read_bytes()
    if method == "s3-presigned":
        got = httpx.get(grant["url"], timeout=60)
        got.raise_for_status()
        return got.content
    raise ValueError(f"cannot read an object granted by {method!r}")


class WorkspaceAccessError(PermissionError):
    """A path outside the granted workspace, or a write under a read grant."""


class Workspace:
    """A granted workspace prefix: the files an effect may read (and write, with a write grant).
    Paths are relative and use `/`."""

    def __init__(self, grant: dict[str, Any]) -> None:
        self.grant = grant
        self.id = grant.get("workspace", "")
        self.access = grant.get("access", "read")
        self.method = grant.get("method")
        if self.method not in ("path", "s3-credentials"):
            raise ValueError(f"cannot use a workspace granted by {self.method!r}")

    @property
    def root(self) -> Path:
        """The workspace folder (a `path` grant only)."""
        if self.method != "path":
            raise WorkspaceAccessError("this workspace is not on a shared filesystem")
        return Path(self.grant["path"])

    @staticmethod
    def _clean(path: str) -> str:
        parts = PurePosixPath(path).parts
        if not parts or path.startswith("/") or any(p in ("..", "") for p in parts):
            raise WorkspaceAccessError(f"{path!r} is not a relative path inside the workspace")
        return "/".join(parts)

    def _writable(self) -> None:
        if self.access != "write":
            raise WorkspaceAccessError("this workspace is granted for reading only")

    def read(self, path: str) -> bytes:
        clean = self._clean(path)
        if self.method == "path":
            return (self.root / clean).read_bytes()
        got = _s3("GET", self.grant, self.grant["prefix"] + clean)
        if got.status_code == 404:
            raise FileNotFoundError(path)
        got.raise_for_status()
        return got.content

    def read_text(self, path: str) -> str:
        return self.read(path).decode()

    def write(self, path: str, data: bytes | str) -> None:
        self._writable()
        clean = self._clean(path)
        data = data.encode() if isinstance(data, str) else data
        if self.method == "path":
            target = self.root / clean
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            return
        _s3("PUT", self.grant, self.grant["prefix"] + clean, data).raise_for_status()

    def delete(self, path: str) -> None:
        self._writable()
        clean = self._clean(path)
        if self.method == "path":
            (self.root / clean).unlink(missing_ok=True)
            return
        got = _s3("DELETE", self.grant, self.grant["prefix"] + clean)
        if got.status_code not in (200, 204, 404):
            got.raise_for_status()

    def exists(self, path: str) -> bool:
        clean = self._clean(path)
        if self.method == "path":
            return (self.root / clean).exists()
        return _s3("HEAD", self.grant, self.grant["prefix"] + clean).status_code == 200

    def list(self, prefix: str = "") -> list[str]:
        """Files under `prefix`, sorted, relative to the workspace."""
        if self.method == "path":
            base = self.root
            if not base.exists():
                return []
            return sorted(
                str(p.relative_to(base)).replace(os.sep, "/")
                for p in base.rglob("*")
                if p.is_file() and str(p.relative_to(base)).replace(os.sep, "/").startswith(prefix)
            )
        found: list[str] = []
        token = ""
        while True:
            query = f"list-type=2&prefix={quote(self.grant['prefix'] + prefix, safe='')}"
            if token:
                query += f"&continuation-token={quote(token, safe='')}"
            got = _s3("GET", self.grant, "", query=query)
            got.raise_for_status()
            tree = ET.fromstring(got.content)
            ns = tree.tag.split("}")[0] + "}" if tree.tag.startswith("{") else ""
            for item in tree.iter(f"{ns}Contents"):
                key = item.findtext(f"{ns}Key") or ""
                found.append(key[len(self.grant["prefix"]) :])
            token = tree.findtext(f"{ns}NextContinuationToken") or ""
            if not token:
                return sorted(found)


__all__ = [
    "CREDENTIAL",
    "PROTOCOL",
    "SDK",
    "SESSION",
    "TokenError",
    "Workspace",
    "WorkspaceAccessError",
    "canonical",
    "digest",
    "get_object",
    "operation",
    "put_object",
    "verify_token",
]
