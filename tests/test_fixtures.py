import ast
import json
from dataclasses import asdict

import pytest

from openfix.fixtures import CALIBRATION, PAIRED, TASKS, Fixture


def test_calibration_and_evaluation_are_disjoint():
    assert len(CALIBRATION) == 5 and len(PAIRED) == 10
    assert len(TASKS) == len({task.number for task in TASKS.values()}) == 15
    assert list(TASKS.values()) == [*CALIBRATION, *PAIRED]
    demo = CALIBRATION[0]
    assert (demo.slug, demo.number) == ("discount", 42)
    assert demo.example.args == [100] and demo.example.expected == 90


@pytest.mark.parametrize("task", TASKS.values(), ids=TASKS.keys())
def test_fixture_contract(task: Fixture):
    assert task.slug.isidentifier() and task.function.isidentifier()
    assert task.title and task.body and task.held_out
    assert len({task.source, task.repair, task.reference}) == 3
    for module in (task.source, task.repair, task.reference):
        (function,) = ast.parse(module).body
        assert isinstance(function, ast.FunctionDef) and function.name == task.function
        for example in (task.example, *task.held_out):
            assert isinstance(example.args, list) and len(example.args) == len(function.args.args)
            assert json.loads(json.dumps(asdict(example), allow_nan=False)) == asdict(example)
    assert all(example.args != task.example.args for example in task.held_out)
    assert f"from subject import {task.function}\n" in task.tests
    cases = {
        node.name
        for node in ast.walk(ast.parse(task.tests))
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }
    assert len(cases) >= 2
