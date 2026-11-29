"""Workspaces on S3 (SeaweedFS 4 in Docker).

What must hold
  * the provider passes the workspace files conformance suite, collectable capability included;
  * workspaces are key prefixes of one bucket and never see each other's files;
  * a store that lets a second create-only write through, or several racing ones, is refused
    before any workspace opens (SeaweedFS 3.80 and 4.00 are, 4.55 is not);
  * `workspace: {provider: s3, ...}` in a configuration builds it; an unknown setting is a
    configuration error.
"""

from __future__ import annotations

import pytest

from entelia.providers.workspace.s3 import S3Workspace, S3WorkspaceError
from entelia.runtime.config import ConfigError, runtime_from_config
from entelia.testing.workspace_contract import *  # noqa: F403


@pytest.fixture
def workspace(endpoint, bucket):
    return S3Workspace(bucket, "contract", endpoint=endpoint)


@pytest.fixture
async def files(workspace):
    return await workspace.open("w")


async def test_workspaces_are_prefixes_of_one_bucket(endpoint, bucket) -> None:
    provider = S3Workspace(bucket, "tenant", endpoint=endpoint)
    one, two = await provider.open("one"), await provider.open("two")
    await one.put("shared/a.txt", b"one")
    await two.put("shared/a.txt", b"two")
    assert await one.get("shared/a.txt") == b"one"
    assert await one.list("") == ["shared/a.txt"] and await two.list("shared") == ["shared/a.txt"]
    keys = [o["Key"] for o in provider.files.client.list_objects_v2(Bucket=bucket)["Contents"]]
    assert sorted(keys) == ["tenant/one/shared/a.txt", "tenant/two/shared/a.txt"]


class _Ignoring:
    """A client like SeaweedFS 3.80: it ignores `If-None-Match` and overwrites."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)


async def test_a_store_that_ignores_create_only_is_refused() -> None:
    provider = S3Workspace("b", client=_Ignoring())
    with pytest.raises(S3WorkspaceError, match="does not honour create-only"):
        await provider.open("w")


@pytest.mark.parametrize(
    ("image", "why"),
    [("chrislusf/seaweedfs:3.80", "does not honour"), ("chrislusf/seaweedfs:4.00", "racing")],
)
async def test_older_seaweedfs_is_refused(image, why) -> None:
    from entelia.providers.workspace.s3.testing import make_bucket, seaweedfs

    with seaweedfs(image) as old:
        provider = S3Workspace(make_bucket(old), endpoint=old)
        with pytest.raises(S3WorkspaceError, match=why):
            await provider.open("w")


async def test_the_configuration_builds_it(endpoint, bucket, tmp_path) -> None:
    config = {"workspace": {"provider": "s3", "bucket": bucket, "endpoint": endpoint}}
    runtime = runtime_from_config(config)
    assert isinstance(runtime.workspaces.provider, S3Workspace)
    with pytest.raises(ConfigError, match="unknown settings"):
        runtime_from_config({"workspace": {"provider": "s3", "bucket": bucket, "acl": "x"}})
