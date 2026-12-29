"""Produce canonical patches with Git, entirely outside the execution worker."""

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .domain import Inconclusive, Request, digest
from .model import Reproduction


@dataclass(frozen=True)
class Change:
    test: str
    reproduction: str
    implementation: str
    tree: str


class ScratchGit:
    """A local object database for approved text. Never clone, fetch or run hooks."""

    def __init__(self, path: Path):
        self.root = path
        path.mkdir(exist_ok=True, parents=True)
        self.git("init", "--quiet", "--template=", "--object-format=sha1", "-b", "main")

    def git(self, *args: str, data: bytes = b"") -> str:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.autocrlf=false",
                    "-c",
                    "core.filemode=false",
                    "-c",
                    "core.hooksPath=/dev/null",
                    *args,
                ],
                cwd=self.root,
                env={
                    "PATH": os.environ.get("PATH", os.defpath),
                    "HOME": str(self.root.resolve()),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_ATTR_NOSYSTEM": "1",
                    "LC_ALL": "C",
                    **{
                        f"GIT_{who}_{key}": value
                        for who in ("AUTHOR", "COMMITTER")
                        for key, value in {
                            "NAME": "OpenFix demo",
                            "EMAIL": "demo@openfix.invalid",
                            "DATE": "2026-12-28T00:00:00Z",
                        }.items()
                    },
                },
                input=data,
                capture_output=True,
                check=True,
                timeout=15,
            )
            return result.stdout.decode()
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise Inconclusive("Git could not construct the approved patch") from exc

    def stage(self, files: dict[str, str]) -> str:
        for name, value in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode())
        self.git("add", "-f", "--", *sorted(files))
        return self.git("write-tree").strip()

    def diff(self, before: str, after: str) -> str:
        return self.git(
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--full-index",
            "--diff-algorithm=myers",
            "--no-renames",
            before,
            after,
            "--",
        )

    def seed(self, files: dict[str, str]) -> str:
        self.git("read-tree", "--empty")
        return self.git("commit-tree", self.stage(files), "-m", "Seed OpenFix fixture").strip()


def patches(request: Request, case: Reproduction, edits: dict[str, str]) -> Change:
    request.candidate(edits)
    test = request.scope.test_code(case)
    with tempfile.TemporaryDirectory(prefix="openfix-diff-") as scratch:
        git = ScratchGit(Path(scratch))
        original = git.stage(request.snapshot.files)
        frozen = git.stage({request.scope.test_path: test})
        candidate = git.stage(edits)
        tree = digest(
            {
                "base": request.snapshot.base_sha,
                "contents": request.snapshot.files | edits | {request.scope.test_path: test},
            }
        )
        reproduction = git.diff(original, frozen)
        implementation = git.diff(frozen, candidate)
        git.git("read-tree", original)
        for patch, target in ((reproduction, frozen), (implementation, candidate)):
            git.git("apply", "--cached", "--whitespace=nowarn", "-", data=patch.encode())
            if git.git("write-tree").strip() != target:
                raise Inconclusive("The patch did not reproduce the inspected Git tree")
        return Change(test, reproduction, implementation, tree)
