"""Workspaces on S3-compatible object storage: executors and consoles on several hosts see the
same files.

    workspace = S3Workspace(bucket="entelia", prefix="prod", endpoint="http://seaweedfs:8333")

    # entelia.yaml
    workspace: {provider: s3, bucket: entelia, prefix: prod, endpoint: "${S3_ENDPOINT}"}

Workspace `w` keeps its file `p` at the key `<prefix>/<w>/<p>`. Credentials come from the
standard AWS sources (environment, profile, instance role), never from the configuration, and
are never logged.

Create-only is a conditional write (`If-None-Match: *`): the object store refuses the second
write of a key, so two executors creating one object cannot both succeed. A store that ignores
the condition, or checks it without excluding a racing write, would silently overwrite published
objects, so the provider checks it the first time a workspace is opened (a probe key written
twice, then a second probe key written by several writers at once; both removed) and refuses a
store where a second write or more than one racing write succeeds (`S3WorkspaceError`).
SeaweedFS 4.55 passes; 3.80 ignores the condition and 4.00 lets racing writes all succeed.

Collectable (garbage collection can remove and age files); not mountable (a sandbox cannot
mount an object store as a folder).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

from entelia.ports.workspace import Files, clean
from entelia.providers.workspaces import ScopedFiles

#: How many times a create is sent again while the store reports a concurrent conditional
#: write of the same key (409), before the key is looked at.
CONFLICT_RETRIES = 20
#: writers sent at once to one probe key when the store is checked
RACERS = 8
SETTINGS = ("bucket", "prefix", "endpoint", "region", "verify_create_only")


class S3WorkspaceError(RuntimeError):
    """The object store cannot hold workspaces as the runtime needs (said with why)."""


def _code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code") or "")


def _status(exc: Exception) -> int:
    response = getattr(exc, "response", None) or {}
    return int((response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)


class _LazyClient:
    """A boto3 S3 client made on first use: reading a configuration never looks up credentials
    or reaches the network (a machine whose AWS settings need more than boto3 failed there)."""

    def __init__(self, endpoint: str | None, region: str | None) -> None:
        self.endpoint, self.region, self._client = endpoint, region, None

    def __getattr__(self, name: str) -> Any:
        if self._client is None:
            import boto3

            self._client = boto3.client(
                "s3",
                endpoint_url=self.endpoint or None,
                region_name=self.region or os.environ.get("AWS_REGION") or "us-east-1",
            )
        return getattr(self._client, name)


class S3Files:
    """Every workspace's files in one bucket under `prefix` (`ScopedFiles` narrows it to one)."""

    def __init__(self, client: Any, bucket: str, prefix: str = "") -> None:
        self.client = client
        self.bucket = bucket
        self.prefix = clean(prefix) + "/" if prefix.strip("/") else ""

    def _key(self, path: str) -> str:
        return self.prefix + clean(path)

    async def _call(self, method: str, **kwargs: Any) -> Any:
        return await asyncio.to_thread(getattr(self.client, method), Bucket=self.bucket, **kwargs)

    async def get(self, path: str) -> bytes:
        try:
            found = await self._call("get_object", Key=self._key(path))
        except Exception as exc:
            if _code(exc) in ("NoSuchKey", "404") or _status(exc) == 404:
                raise FileNotFoundError(path) from exc
            raise
        return await asyncio.to_thread(found["Body"].read)

    async def put(self, path: str, data: bytes) -> None:
        await self._call("put_object", Key=self._key(path), Body=data)

    async def create(self, path: str, data: bytes) -> bool:
        """Write `path` only if no file is there; False when one is (never overwritten)."""
        for _ in range(CONFLICT_RETRIES):
            try:
                await self._call("put_object", Key=self._key(path), Body=data, IfNoneMatch="*")
                return True
            except Exception as exc:
                if _code(exc) == "PreconditionFailed" or _status(exc) == 412:
                    return False
                if _status(exc) != 409:  # 409: another conditional write of the key is running
                    raise
            await asyncio.sleep(0.05)
        if await self.exists(path):
            return False
        raise S3WorkspaceError(f"create {path}: the store kept reporting a conflicting write")

    async def exists(self, path: str) -> bool:
        try:
            await self._call("head_object", Key=self._key(path))
            return True
        except Exception as exc:
            if _status(exc) == 404 or _code(exc) in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    async def list(self, prefix: str) -> list[str]:
        """Files under the folder `prefix` (every file when empty), sorted."""
        start = prefix.strip("/")
        folder = self.prefix + (clean(start) + "/" if start else "")
        found: list[str] = []
        token: str | None = None
        while True:
            extra = {"ContinuationToken": token} if token else {}
            page = await self._call("list_objects_v2", Prefix=folder, **extra)
            found += [o["Key"].removeprefix(self.prefix) for o in page.get("Contents") or []]
            token = page.get("NextContinuationToken")
            if not page.get("IsTruncated") or not token:
                return sorted(found)

    # ---- upkeep (collectable) ------------------------------------------------------------------
    async def remove(self, path: str) -> bool:
        if not await self.exists(path):
            return False
        await self._call("delete_object", Key=self._key(path))
        return True

    async def modified(self, path: str) -> float:
        try:
            head = await self._call("head_object", Key=self._key(path))
        except Exception as exc:
            if _status(exc) == 404:
                raise FileNotFoundError(path) from exc
            raise
        return float(head["LastModified"].timestamp())

    async def prune(self, prefix: str) -> int:
        return 0  # an object store has no folders


class S3Workspace:
    """Each workspace is a key prefix in one bucket. `client`: a boto3 S3 client (made from
    `endpoint` and `region` with the standard credential sources when not given)."""

    capabilities = frozenset({"collectable"})

    def __init__(
        self,
        bucket: str,
        prefix: str = "",
        *,
        endpoint: str | None = None,
        region: str | None = None,
        client: Any = None,
        verify_create_only: bool = True,
    ) -> None:
        if not bucket:
            raise ValueError("bucket is required")
        self.files = S3Files(client or _LazyClient(endpoint, region), bucket, prefix)
        self.endpoint = endpoint or "aws"
        self._verified = not verify_create_only
        self._lock = asyncio.Lock()

    async def verify(self) -> None:
        """Refuse a store whose create-only write lets a second write of one key through."""
        where = f"the object store at {self.endpoint} (bucket {self.files.bucket})"
        probe = f".entelia/create-only-check/{uuid.uuid4().hex}"
        racing = f"{probe}-race"
        try:
            first = await self.files.create(probe, b"1")
            second = await self.files.create(probe, b"2")
            won = await asyncio.gather(
                *(self.files.create(racing, b"%d" % i) for i in range(RACERS))
            )
        except Exception as exc:
            raise S3WorkspaceError(f"{where} cannot be used: {type(exc).__name__}: {exc}") from exc
        finally:
            for key in (probe, racing):
                await self.files.remove(key)
        if not first or second:
            raise S3WorkspaceError(
                f"{where} does not honour create-only writes (If-None-Match: *): a published "
                "object could be overwritten, so it cannot hold workspaces"
            )
        if won.count(True) != 1:
            raise S3WorkspaceError(
                f"{where} lets racing create-only writes all succeed ({won.count(True)} of "
                f"{RACERS}): two executors could both publish one object, so it cannot hold "
                "workspaces"
            )

    async def open(self, workspace_id: str) -> Files:
        if not self._verified:
            async with self._lock:
                if not self._verified:
                    await self.verify()
                    self._verified = True
        return ScopedFiles(self.files, workspace_id)

    async def close(self) -> None:
        return None


def from_config(settings: dict[str, Any], base: Path | None = None) -> S3Workspace:
    """`workspace: {provider: s3, bucket, prefix?, endpoint?, region?, verify_create_only?}`."""
    unknown = sorted(set(settings) - set(SETTINGS))
    if unknown:
        raise ValueError(f"unknown settings {unknown}; known: {list(SETTINGS)}")
    return S3Workspace(
        str(settings.get("bucket") or ""),
        str(settings.get("prefix") or ""),
        endpoint=settings.get("endpoint") or None,
        region=settings.get("region") or None,
        verify_create_only=bool(settings.get("verify_create_only", True)),
    )


__all__ = ["S3Files", "S3Workspace", "S3WorkspaceError", "from_config"]
