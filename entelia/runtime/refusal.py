"""What the execution protocol refuses, with the HTTP status the server answers."""

from __future__ import annotations


class ProtocolError(ValueError):
    """A request the protocol refuses; `status` is its HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


__all__ = ["ProtocolError"]
