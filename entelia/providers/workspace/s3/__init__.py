"""Extra `workspace-s3`: workspaces on S3-compatible storage (`workspace: {provider: s3, ...}`)."""

from .workspace import S3Files, S3Workspace, S3WorkspaceError, from_config

__all__ = ["S3Files", "S3Workspace", "S3WorkspaceError", "from_config"]
