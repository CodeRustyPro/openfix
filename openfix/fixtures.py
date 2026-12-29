"""Synthetic issues for the scripted demo and independent offline grading."""

import json
from dataclasses import dataclass
from pathlib import Path
from textwrap import indent


@dataclass(frozen=True)
class Example:
    args: list
    expected: object


@dataclass(frozen=True)
class Fixture:
    slug: str
    number: int
    title: str
    body: str
    function: str
    source: str
    tests: str
    example: Example
    repair: str
    held_out: list[Example]
    reference: str


def _fixture(row: dict) -> Fixture:
    name = row["function"]

    def module(body: str) -> str:
        return f"def {name}({row['params']}):\n{indent(body, '    ')}\n"

    suite = f"import unittest\nfrom subject import {name}\n\n\nclass ExistingTests(unittest.TestCase):\n"
    for case, (args, result) in row["tests"].items():
        call = f"{name}({', '.join(map(repr, args))})"
        suite += f"    def test_{case}(self):\n        self.assertEqual({call}, {result!r})\n\n"
    return Fixture(
        slug=row["slug"],
        number=row["number"],
        title=row["title"],
        body=row["body"],
        function=name,
        source=module(row["source"]),
        tests=suite.rstrip() + "\n",
        example=Example(*row["example"]),
        repair=module(row["repair"]),
        held_out=[Example(*case) for case in row["held_out"]],
        reference=module(row["reference"]),
    )


_data = json.loads(Path(__file__).with_name("fixtures.json").read_text(encoding="utf-8"))
CALIBRATION = tuple(_fixture(row) for row in _data["calibration"])
PAIRED = tuple(_fixture(row) for row in _data["paired"])
TASKS = {task.slug: task for task in (*CALIBRATION, *PAIRED)}
