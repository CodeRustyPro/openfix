"""Work on a real repository inside one gVisor container, through the Go supervisor."""

import json
import subprocess
from dataclasses import dataclass
from typing import Self

from .domain import Refused


@dataclass(frozen=True)
class Completed:
    exit_code: int
    timed_out: bool
    output: str
    seconds: float
    truncated: bool = False


class Container:
    """One container for one attempt. Files changed by one command are there for the next."""

    def __init__(self, supervisor: str, image: str):
        self._supervisor = supervisor
        self._image = image
        self.name = ""

    def _call(self, *args: str, stdin: str = "") -> str:
        done = subprocess.run(
            [self._supervisor, *args], input=stdin, capture_output=True, text=True, check=False
        )
        if done.returncode:
            raise Refused(done.stderr.strip() or "The supervisor failed")
        return done.stdout

    def __enter__(self) -> Self:
        self.name = self._call("start", "-image", self._image).strip()
        return self

    def __exit__(self, *_: object) -> None:
        self._call("stop", self.name)

    def run(self, *command: str, stdin: str = "", timeout: int = 600) -> Completed:
        """A failing or timed-out command is a result. Refused means there is no result.

        Long output keeps its start and end, and sets `truncated`.
        """
        options = ["-timeout", f"{timeout}s", *(["-stdin"] if stdin else [])]
        return Completed(
            **json.loads(self._call("run", *options, self.name, *command, stdin=stdin))
        )
