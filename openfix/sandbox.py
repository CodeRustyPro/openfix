"""Execute small, approved Python snapshots in fresh WASI instances."""

import hashlib
import io
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from . import _wasm_worker as worker

RUNTIME_URL = (
    "https://github.com/brettcannon/cpython-wasi-build/releases/download/"
    "v3.15.3/python-3.15.3-wasi_sdk-33.zip"
)
RUNTIME_SHA256 = "5c16423350e8ea3fc91d197ba17a3bff79e3ff17e4378c8e47f8f69be277ae09"
_TIMEOUT = 5
_ARCHIVE_BYTES = 16 << 20
_MAX_FILES = 128
_MAX_SOURCE = 1 << 20
_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_SOURCE = re.compile(rf"(?:{_NAME}/)*{_NAME}\.py")
_DETAILS = {"passed": "", "failed": "AssertionError", "error": "exception", "skipped": "skipped"}


class SandboxError(Exception):
    """The requested check could not produce trustworthy evidence."""


@dataclass(frozen=True)
class TestResult:
    test_id: str
    status: str
    detail: str = ""


def _verified(stream: BinaryIO) -> bytes:
    data = stream.read(_ARCHIVE_BYTES + 1)
    if hashlib.sha256(data).hexdigest() != RUNTIME_SHA256:
        raise SandboxError("CPython WASI archive digest mismatch")
    return data


def fetch_runtime(destination: Path) -> None:
    """Explicit provisioning only. A failed download leaves the previous file intact."""
    try:
        with urllib.request.urlopen(RUNTIME_URL, timeout=60) as stream:
            data = _verified(stream)
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            target = Path(directory) / "runtime.zip"
            target.write_bytes(data)
            target.replace(destination)
    except OSError:
        raise SandboxError("could not provision CPython WASI") from None


def _unpack(archive: Path, root: Path) -> None:
    with archive.open("rb") as stream:
        data = _verified(stream)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        for item in package.infolist():
            if not (item.filename == "python.wasm" or item.filename.startswith("lib/")):
                continue
            name = Path(item.filename)
            if name.is_absolute() or ".." in name.parts:
                raise SandboxError("unsafe runtime path")
            path = root / name
            if item.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as target:
                target.write(package.read(item))


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _validate(files: dict[str, str]) -> None:
    if not isinstance(files, dict) or not 0 < len(files) <= _MAX_FILES:
        raise SandboxError("invalid snapshot size")
    size = 0
    names = set()
    for name, content in files.items():
        if (
            not isinstance(name, str)
            or len(name) > 240
            or not _SOURCE.fullmatch(name)
            or name.lower().startswith("_openfix_")
            or name.lower() in names
            or not isinstance(content, str)
            or len(content) > _MAX_SOURCE
        ):
            raise SandboxError("unsupported snapshot entry")
        names.add(name.lower())
        size += len(content.encode("utf-8", "surrogatepass"))
        if size > _MAX_SOURCE:
            raise SandboxError("oversized snapshot")


class Sandbox:
    def __init__(self, archive: Path):
        self._process: subprocess.Popen[bytes] | None = None
        self._directory = tempfile.TemporaryDirectory()
        self._root = Path(self._directory.name)
        try:
            _unpack(archive, self._root)
            self._driver = Path(__file__).with_name("_guest.py").read_bytes()
            script = Path(worker.__file__).resolve()
            self._worker_digest = hashlib.sha256(script.read_bytes()).hexdigest()
            self._process = subprocess.Popen(
                [sys.executable, "-I", "-B", "-u", str(script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={},
                cwd=self._root,
            )
            if self._receive(30) != b"ready":
                raise SandboxError("WASI worker failed to initialize")
        except SandboxError:
            self.close()
            raise
        except (OSError, ValueError, zipfile.BadZipFile):
            self.close()
            raise SandboxError("verified WASI runtime unavailable") from None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            with process:
                process.kill()
        self._directory.cleanup()

    @property
    def environment(self) -> dict[str, Any]:
        return {
            "runtime": "CPython 3.15.3 wasm32-wasip1",
            "image_sha256": RUNTIME_SHA256,
            "wasmtime": worker.WASMTIME,
            "worker_sha256": self._worker_digest,
            "harness_sha256": hashlib.sha256(self._driver).hexdigest(),
            "argv": list(worker.ARGV),
            "env": {"PYTHONHOME": "/"},
            "readonly": ["/lib", "/work"],
            "limits": {
                "fuel": worker.FUEL,
                "wall_seconds": _TIMEOUT,
                "memory_bytes": worker.MEMORY_BYTES,
                "output_bytes": worker.OUTPUT_BYTES,
                "child_processes": 0,
                "files": _MAX_FILES,
                "source_bytes": _MAX_SOURCE,
            },
        }

    def _receive(self, seconds: int) -> bytes:
        if self._process is None or self._process.stdout is None:
            raise SandboxError("WASI worker unavailable")
        pipe = self._process.stdout
        deadline = time.monotonic() + seconds
        response = bytearray()
        while len(response) <= worker.OUTPUT_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([pipe], [], [], remaining)[0]:
                self.close()
                raise SandboxError("WASI worker deadline exceeded")
            chunk = os.read(pipe.fileno(), 8192)
            if not chunk:
                break
            response.extend(chunk)
            if response.endswith(b"\n") and len(response) <= worker.OUTPUT_BYTES:
                return bytes(response[:-1])
        self.close()
        raise SandboxError("WASI worker terminated or exceeded its output limit")

    def _run(self, files: dict[str, str], request: dict) -> Any:
        _validate(files)
        if self._process is None or self._process.stdin is None:
            raise SandboxError("WASI worker unavailable")
        try:
            payload = _json(request)
            if len(payload) > worker.OUTPUT_BYTES or json.loads(payload) != request:
                raise SandboxError("oversized or invalid guest request")
            with tempfile.TemporaryDirectory(dir=self._root) as directory:
                root = Path(directory)
                for name, content in files.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content.encode())
                (root / "_openfix_driver.py").write_bytes(self._driver)
                (root / "_openfix_request.json").write_bytes(payload)
                self._process.stdin.write(root.name.encode() + b"\n")
                self._process.stdin.flush()
                raw = self._receive(_TIMEOUT)
            result = json.loads(raw)
            if not isinstance(result, dict) or result.keys() != {"value"} or raw != _json(result):
                raise SandboxError("invalid guest output")
            return result["value"]
        except (OSError, TypeError, ValueError, RecursionError):
            raise SandboxError("guest execution inconclusive") from None

    def permits(self, original: str, candidate: str, function: str) -> bool:
        files = {"original.py": original, "candidate.py": candidate}
        return self._run(files, {"inspect_edit": function}) is True

    def observe(self, files: dict[str, str], module: str, function: str, args: list) -> Any:
        if (
            not isinstance(module, str)
            or not re.fullmatch(rf"{_NAME}(?:\.{_NAME})*", module)
            or not isinstance(function, str)
            or not re.fullmatch(_NAME, function)
            or not isinstance(args, list)
            or not isinstance(files, dict)
            or not {module.replace(".", "/") + suffix for suffix in (".py", "/__init__.py")}
            & files.keys()
        ):
            raise SandboxError("unsupported observation")
        return self._run(files, {"module": module, "function": function, "args": args})

    def tests(self, files: dict[str, str], paths: list[str]) -> list[TestResult]:
        if (
            not isinstance(paths, list)
            or not paths
            or not isinstance(files, dict)
            or any(not isinstance(path, str) or path not in files for path in paths)
            or len(set(paths)) != len(paths)
        ):
            raise SandboxError("invalid test selection")
        rows = self._run(files, {"paths": paths})
        if not isinstance(rows, list) or not rows:
            raise SandboxError("empty test results")
        modules = {name[:-3].replace("/", ".") for name in paths}
        seen = set()
        covered = set()
        results = []
        for row in rows:
            if (
                not isinstance(row, list)
                or len(row) != 2
                or not all(isinstance(item, str) for item in row)
            ):
                raise SandboxError("invalid test result")
            name, status = row
            module = name.rsplit(".", 2)[0]
            if (
                module not in modules
                or not re.fullmatch(rf"{re.escape(module)}\.{_NAME}\.test\w*", name, re.ASCII)
                or name in seen
                or status not in _DETAILS
            ):
                raise SandboxError("invalid test identity or status")
            seen.add(name)
            covered.add(module)
            results.append(TestResult(name, status, _DETAILS[status]))
        if covered != modules:
            raise SandboxError("incomplete test collection")
        return results

    def probe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sentinel = Path(directory) / "outside"
            sentinel.write_text("dummy")
            if self.observe({"check.py": _PROBE}, "check", "check", [str(sentinel)]) is not True:
                raise SandboxError("WASI isolation check failed")


_PROBE = """
import os, sys
def check(outside):
    if sys.platform != "wasi" or dict(os.environ) != {"PYTHONHOME": "/"}:
        return False
    if hasattr(os, "fork") or hasattr(os, "execv"):
        return False
    try:
        import socket
        socket.socket()
        return False
    except (ImportError, OSError):
        pass
    for path, mode in [(outside, "rb"), ("/work/check.py", "ab"), ("/work/new", "wb")]:
        try:
            open(path, mode).close()
            return False
        except OSError:
            pass
    return True
"""
