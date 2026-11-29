"""The engine binary: find it, install it, and run it as a child process.

The engine is one program (`entelia-engine`), built in two distributions: `standalone` (SQLite and
a local folder; the default here) and `server` (also PostgreSQL and S3). The Python package does
not contain it; it is found, in order, at:

    the path given, $ENTELIA_ENGINE_BIN, `entelia-engine` on PATH, ~/.entelia/bin/entelia-engine

`entelia engine install` downloads the release binary for this platform into ~/.entelia/bin.
"""

from __future__ import annotations

import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from . import __version__

REPOSITORY = "kimGreg/entelia"
HOME = Path(os.environ.get("ENTELIA_HOME", Path.home() / ".entelia"))


class EngineNotFound(FileNotFoundError):
    pass


def installed_path() -> Path:
    return HOME / "bin" / ("entelia-engine.exe" if os.name == "nt" else "entelia-engine")


def find(binary: str | os.PathLike | None = None) -> Path:
    for candidate in (
        binary,
        os.environ.get("ENTELIA_ENGINE_BIN"),
        shutil.which("entelia-engine"),
        installed_path(),
    ):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise EngineNotFound(
        "no entelia-engine binary: run `entelia engine install`, put entelia-engine on PATH, "
        "or set ENTELIA_ENGINE_BIN"
    )


def asset_name(version: str, build: str = "standalone") -> str:
    system = platform.system()
    if system == "Windows":
        return f"entelia-engine-{build}-{version}-windows-x64.exe"
    if system == "Darwin":
        return f"entelia-engine-{build}-{version}-macos-arm64"
    return f"entelia-engine-{build}-{version}-linux-x64"


def install(
    version: str = __version__, build: str = "standalone", target: Path | None = None
) -> Path:
    """Download the release binary into ~/.entelia/bin (GitHub releases)."""
    tag = version if version.startswith("v") else f"v{version}"
    url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{asset_name(tag[1:], build)}"
    target = target or installed_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as got:
        if got.status_code != 200:
            raise EngineNotFound(f"{url}: {got.status_code}")
        partial = target.with_suffix(".partial")
        with partial.open("wb") as out:
            for chunk in got.iter_bytes():
                out.write(chunk)
    partial.replace(target)
    target.chmod(target.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return target


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class EngineProcess:
    """An engine running as a child process, on a data folder or a configuration file."""

    def __init__(self, data_dir: str | os.PathLike | None = None, *, config: str | os.PathLike | None = None,
                 port: int | None = None, token: str | None = None, binary: str | os.PathLike | None = None,
                 env: dict[str, str] | None = None, log: str | os.PathLike | None = None) -> None:  # fmt: skip
        self.binary = find(binary)
        self.port = port or free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.data_dir = Path(data_dir) if data_dir else None
        self.config = config
        self.token = token
        self.env = env or {}
        self.log_path = Path(log) if log else None
        self.process: subprocess.Popen | None = None

    def args(self) -> list[str]:
        args = [str(self.binary), "serve", "--port", str(self.port)]
        if self.config:
            args += ["--config", str(self.config)]
        else:
            args += ["--data-dir", str(self.data_dir or ".entelia")]
        if self.token:
            args += ["--token", self.token]
        return args

    def start(self, timeout: float = 30) -> EngineProcess:
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_path or Path(tempfile.gettempdir()) / f"entelia-engine-{self.port}.log"
        self._log = log_path.open("ab")
        self.log_path = log_path
        self.process = subprocess.Popen(self.args(), stdout=self._log, stderr=subprocess.STDOUT,
                                        env={**os.environ, **self.env})  # fmt: skip
        deadline = time.monotonic() + timeout
        while True:
            if self.process.poll() is not None:
                raise RuntimeError(f"the engine exited ({self.process.returncode}): {self.tail()}")
            try:
                if httpx.get(f"{self.url}/api/health", timeout=1).status_code < 500:
                    return self
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                self.stop()
                raise TimeoutError(f"the engine did not answer on {self.url}: {self.tail()}")
            time.sleep(0.05)

    def tail(self, lines: int = 30) -> str:
        try:
            return "\n".join(Path(self.log_path).read_text(errors="replace").splitlines()[-lines:])
        except (OSError, TypeError):
            return ""

    def stop(self, timeout: float = 10) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout)
        if getattr(self, "_log", None):
            self._log.close()

    def __enter__(self) -> EngineProcess:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def main_install(argv: list[str]) -> int:
    build = "server" if "--server" in argv else "standalone"
    path = install(build=build)
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main_install(sys.argv[1:]))


__all__ = ["EngineNotFound", "EngineProcess", "asset_name", "find", "free_port", "install"]
