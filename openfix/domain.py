"""The pilot works on named pure functions in explicitly selected Python files."""

import hashlib
import json
import keyword
import re
import tomllib
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .github import Installation, Snapshot
from .model import Reproduction

POLICY = "python-function-v1"
type Mode = Literal["demo", "github", "evaluation"]
type Condition = Literal["reproduce", "baseline"]


class Refused(Exception):
    """A policy or evidence check failed. Messages must be safe for users and audit logs."""


class Inconclusive(Refused):
    """A required result could not be established."""


def encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(value: object) -> str:
    return sha(encode(value))


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True, allow_inf_nan=False
    )


_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}"
    r"|(?i:\b(?:api[_-]?key|password|secret|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{6,})"
)
_UNSAFE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)


def inspect_text(text: str) -> None:
    if _UNSAFE.search(text) or _CREDENTIAL.search(text):
        raise Refused("Input contains control characters or potential credentials")


def inspect_files(files: dict[str, str]) -> None:
    for path, text in files.items():
        inspect_text(text)
        if (not text.strip() and not path.endswith("/__init__.py")) or len(
            text.encode()
        ) > 128 * 1024:
            raise Refused("Empty or oversized Python file")
    if sum(len(text.encode()) for text in files.values()) > 700_000:
        raise Refused("Selected source exceeds pilot size limit")


def check_case(case: Reproduction) -> None:
    if len(case.args) > 32 or len(encode(case.model_dump())) > 4096:
        raise Refused("Example exceeds the pilot limits")
    inspect_text(str(case.model_dump()))


class Scope(Record):
    number: int = Field(gt=0, le=2**31 - 1)
    module: str = Field(
        pattern=r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)*$", max_length=120
    )
    function: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$", max_length=80)
    sources: list[str] = Field(min_length=1, max_length=32)
    tests: list[str] = Field(min_length=1, max_length=32)
    example: Reproduction | None = None

    @property
    def paths(self) -> list[str]:
        return self.sources + self.tests

    @property
    def target(self) -> str:
        return self.module.replace(".", "/") + ".py"

    @property
    def test_path(self) -> str:
        return f"tests/test_openfix_{self.number}.py"

    @property
    def test_id(self) -> str:
        return f"tests.test_openfix_{self.number}.OpenFixRegression.test_issue_{self.number}"

    @model_validator(mode="after")
    def valid(self) -> Self:
        parts = self.module.split(".")
        if any(keyword.iskeyword(name) for name in [*parts, self.function]):
            raise ValueError("Invalid Python identifier")
        if self.target not in self.sources:
            raise ValueError("The target module must be a selected source")
        names = self.paths + [self.test_path]
        if len({path.casefold() for path in names}) != len(names):
            raise ValueError("Paths must be distinct and regression test must be new")
        for path in self.paths:
            if len(path) > 200 or not re.fullmatch(
                r"(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.py", path, re.ASCII
            ):
                raise ValueError("Use relative Python file paths")
            segments = path.lower().split("/")
            name = segments[-1]
            if path in self.tests:
                if not re.fullmatch(r"tests/test_[A-Za-z0-9_]+\.py", path):
                    raise ValueError("Only tests/test_*.py unittest modules are supported")
            elif (
                {"test", "tests", "scripts", "build", "ci", "tools"} & set(segments)
                or name.startswith(("test_", "_openfix_"))
                or name.endswith("_test.py")
                or name
                in {
                    "setup.py",
                    "conftest.py",
                    "noxfile.py",
                    "test.py",
                    "tests.py",
                    "sitecustomize.py",
                    "usercustomize.py",
                    "manage.py",
                    "build.py",
                    "release.py",
                }
            ):
                raise ValueError("Selected source is outside the pilot")
        if self.example is not None:
            check_case(self.example)
        return self

    def test_code(self, case: Reproduction) -> str:
        check_case(case)
        normalized = json.loads(encode(case.model_dump()))
        args = ", ".join(ascii(item) for item in normalized["args"])
        return (
            "import unittest\n\n"
            f"from {self.module} import {self.function} as _target\n\n\n"
            "class OpenFixRegression(unittest.TestCase):\n"
            f"    def test_issue_{self.number}(self):\n"
            f"        self.assertEqual(_target({args}), {ascii(normalized['expected'])})\n"
        )


class Consent(Record):
    installation: Installation
    bugs: list[Scope] = Field(min_length=1)
    allow_model_upload: bool = False
    allow_draft: bool = False

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({bug.number for bug in self.bugs}) != len(self.bugs):
            raise ValueError("Each issue must have one explicit scope")
        return self

    def bug(self, number: int) -> Scope:
        for scope in self.bugs:
            if scope.number == number:
                return scope
        raise Refused("Issue not in the approved bug list")

    @classmethod
    def read(cls, path: Path) -> Self:
        try:
            with path.open("rb") as stream:
                return cls.model_validate(tomllib.load(stream))
        except (OSError, ValueError) as exc:
            raise Refused("Consent file missing or invalid. Check the example TOML") from exc


class Request(Record):
    snapshot: Snapshot
    scope: Scope
    mode: Mode
    consent_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    condition: Condition = "reproduce"
    policy: Literal["python-function-v1"] = POLICY

    @model_validator(mode="after")
    def validate_inputs(self) -> Self:
        snap = self.snapshot
        if self.condition == "baseline" and self.mode != "evaluation":
            raise ValueError("The baseline arm is offline only")
        if self.scope.number != snap.trigger.number or set(snap.files) != set(self.scope.paths):
            raise ValueError("Source selection does not match the authorization")
        if not re.fullmatch("[0-9a-f]{40}", snap.base_sha):
            raise ValueError("An exact Git commit is required")
        if not snap.title.strip() or len(snap.title) > 512 or len(snap.body) > 16384:
            raise Refused("Missing title or oversized issue")
        if len(snap.title.splitlines()) != 1 or "\r" in snap.title:
            raise Refused("Invalid issue title")
        inspect_text(snap.title + "\n" + snap.body)
        inspect_files(snap.files)
        return self

    @property
    def reference(self) -> str:
        trigger = self.snapshot.trigger
        return f"{trigger.repo}#{trigger.number}"

    def view(self) -> dict:
        snap = self.snapshot
        return {
            "issue": {"title": snap.title, "body": snap.body, "number": self.scope.number},
            "module": self.scope.module,
            "function": self.scope.function,
            "sources": {p: snap.files[p] for p in self.scope.sources},
            "example": self.scope.example.model_dump() if self.scope.example else None,
        }

    def candidate(self, edits: dict[str, str]) -> dict[str, str]:
        if set(edits) != {self.scope.target}:
            raise Refused("Only the selected function module may change")
        if any(content == self.snapshot.files[path] for path, content in edits.items()):
            raise Refused("The proposed edit does not change its source")
        result = self.snapshot.files | edits
        inspect_files(result)
        return result
