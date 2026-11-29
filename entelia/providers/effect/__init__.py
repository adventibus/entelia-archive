"""Effect providers: how an effect is carried out. Built in: `python` (a module's `@tool`
functions). Extras: `effect-mcp` (`.mcp`), `effect-opensandbox` (`.opensandbox`)."""

from .python import PythonProvider

__all__ = ["PythonProvider"]
