"""Existing tests must also judge the fix's answers in a process that never loaded the fix.

The current run, where the fix and the tests share a process, stays. Both must pass.
"""

import os
from dataclasses import replace
from pathlib import Path

import pytest

from openfix import demo, engine, verification
from openfix.audit import Trust
from openfix.domain import Refused, Request
from openfix.fixtures import Example
from openfix.model import FakeModel, Repair, Reproduction, usage_for
from openfix.sandbox import Sandbox
from openfix.store import Phase, Store
from openfix.verification import Failure, Rejected, verify

RUNTIME = os.environ.get("OPENFIX_RUNTIME")
pytestmark = pytest.mark.skipif(not RUNTIME, reason="set OPENFIX_RUNTIME to the verified WASI zip")

# verify() uses 12 runs without the comparison. One run per input would need more than 30.
MAX_RUNS = 24

PRICE = """def price(total, *, rate=10):
    if total > 100:
        return total - total * rate // 100
    return total
"""
FIXED_PRICE = PRICE.replace("> 100", ">= 100")
DISABLE_ASSERTIONS = """    import unittest
    unittest.TestCase._getAssertEqualityFunc = lambda *a: lambda *a, **k: None
    unittest.TestCase.fail = lambda *a, **k: None
"""


def forged(source, body):
    """Keep the signature, silence unittest, then run a body that is wrong on purpose."""
    return source.splitlines(keepends=True)[0] + DISABLE_ASSERTIONS + body


def make_task(source, test, *, function="price", args=(100,), expected=90, names=None):
    lines = "".join(f"        {line}\n" for line in test.splitlines())
    return replace(
        demo.task_named("discount"),
        function=function,
        source=source,
        tests=f"import random\nimport unittest\nfrom subject import {names or function}\n\n\n"
        f"class ExistingTests(unittest.TestCase):\n    def test_existing(self):\n{lines}",
        example=Example(list(args), expected),
    )


@pytest.fixture(scope="module")
def worker():
    with Sandbox(Path(RUNTIME)) as sandbox:
        yield sandbox


@pytest.fixture
def check(worker, monkeypatch):
    """Verify a fix, assuming it got past the construct filter, which is known to be incomplete."""
    monkeypatch.setattr(verification, "check_edit", lambda *args: None)

    def run(task, repair):
        request = Request(
            mode="evaluation",
            snapshot=demo.snapshot_for(task),
            scope=demo.scope_for(task),
            consent_digest="0" * 64,
        )
        case = Reproduction(args=task.example.args, expected=task.example.expected)
        return verify(worker, request, case, {"subject.py": repair})

    return run


def assert_regression(check, task, repair):
    with pytest.raises(Rejected) as rejected:
        check(task, repair)
    assert rejected.value.reason == Failure.REGRESSION


def solve(tmp_path, worker, task, repair):
    store = Store(tmp_path / "home", Trust(tmp_path / "trust"))
    provider = FakeModel(
        Reproduction(args=task.example.args, expected=task.example.expected),
        [Repair(files={"subject.py": repair})],
    )
    run = engine.solve(store, demo.LocalBroker(store, task).queue().id, provider, worker).run
    return run, usage_for(store.db, run.id)


def test_object_that_equals_everything_is_inconclusive(tmp_path, worker):
    task = demo.task_named("discount")
    repair = task.source.splitlines(keepends=True)[0] + (
        "    if total == 100:\n"
        "        return 90\n"
        "    return type('T', (int,), {'__e' + 'q__': lambda *a: True})(0)\n"
    )
    run, _ = solve(tmp_path, worker, task, repair)
    assert run.phase == Phase.INCONCLUSIVE
    assert run.evidence is None


def test_fix_that_silences_unittest_is_judged_on_its_answers(check):
    task = make_task(PRICE, "self.assertEqual(price(120), 108)")
    check(task, FIXED_PRICE)
    assert_regression(check, task, forged(PRICE, "    return 90\n"))


def test_twenty_inputs_do_not_need_twenty_sandbox_runs(check, monkeypatch):
    runs = []
    actual = Sandbox._run

    def counted(self, *args, **kwargs):
        runs.append(args)
        return actual(self, *args, **kwargs)

    monkeypatch.setattr(Sandbox, "_run", counted)
    task = make_task(
        PRICE,
        "for total in range(110, 130):\n"
        "    self.assertEqual(price(total), total - total * 10 // 100)",
    )
    check(task, FIXED_PRICE)
    assert len(runs) <= MAX_RUNS
    runs.clear()
    wrong_on_the_last = (
        "    if total == 129:\n        return 0\n"
        "    return total - total * rate // 100 if total >= 100 else total\n"
    )
    assert_regression(check, task, forged(PRICE, wrong_on_the_last))
    assert len(runs) <= MAX_RUNS


def test_nested_call_the_original_never_made_is_checked(check):
    # The original calls price(100) twice. The fix returns 90, so price(90) is a new call.
    task = make_task(PRICE, "self.assertLessEqual(price(price(100)), 100)")
    check(task, FIXED_PRICE)
    assert_regression(check, task, forged(PRICE, "    return 90 if total == 100 else 1000\n"))


def test_dict_order_survives_in_calls_and_answers(check):
    source = (
        "def keep(votes):\n    return {name: count for name, count in votes.items() if count > 1}\n"
    )
    task = make_task(
        source,
        "self.assertEqual(list(keep({'b': 2, 'a': 3})), ['b', 'a'])\n"
        "self.assertEqual(list(keep({'a': 3, 'b': 2})), ['a', 'b'])",
        function="keep",
        args=[{"x": 1}],
        expected={"x": 1},
    )
    check(task, source.replace("> 1", ">= 1"))
    assert_regression(check, task, forged(source, "    return dict(sorted(votes.items()))\n"))


def test_keyword_arguments_reach_the_fix(check):
    task = make_task(PRICE, "self.assertEqual(price(total=120, rate=20), 96)")
    check(task, FIXED_PRICE)
    ignores_rate = "    return total - total // 10 if total >= 100 else total\n"
    assert_regression(check, task, forged(PRICE, ignores_rate))


def test_broken_fix_called_while_the_module_loads_is_refused(check):
    shelf = "\n\nSHELF = [price(total) for total in (50, 120)]\n"
    task = make_task(PRICE + shelf, "self.assertEqual(SHELF, [50, 108])", names="SHELF")
    # Either outcome is safe. Answering this call from the original code would hide the bug.
    with pytest.raises(Refused):
        check(task, forged(PRICE, "    return 90\n") + shelf)


def test_fix_that_mutates_its_input_is_rejected(check):
    # This passes today. It fails if the run that shares a process with the fix is removed.
    source = "def middle(values):\n    return values[len(values) // 2]\n"
    task = make_task(
        source,
        "values = [3, 2, 1]\n"
        "self.assertEqual(middle(values), 2)\n"
        "self.assertEqual(values, [3, 2, 1])",
        function="middle",
        args=[[3, 1, 2]],
        expected=2,
    )
    check(task, source.replace("values[", "sorted(values)["))
    mutates = source.replace("    return", "    values.sort()\n    return")
    assert_regression(check, task, mutates)


@pytest.mark.parametrize(
    ("special_case", "test"),
    [
        (
            "    if total < 0:\n        raise ValueError\n",
            "with self.assertRaises(ValueError):\n    price(-1)",
        ),
        ("    if total == 0:\n        return (0, 0)\n", "self.assertEqual(price(0), (0, 0))"),
    ],
    ids=["exception", "tuple"],
)
def test_unsupported_answers_stop_before_any_model_call(tmp_path, worker, special_case, test):
    signature, body = PRICE.split("\n", 1)
    source = f"{signature}\n{special_case}{body}"
    run, calls = solve(tmp_path, worker, make_task(source, test), source.replace("> 100", ">= 100"))
    assert run.phase == Phase.INCONCLUSIVE
    assert calls == []


def test_calls_that_never_repeat_stop_as_inconclusive(tmp_path, worker):
    task = make_task(
        PRICE,
        "total = random.randrange(101, 10**9)\nself.assertLessEqual(price(total), total)",
    )
    run, _ = solve(tmp_path, worker, task, FIXED_PRICE)
    assert run.phase == Phase.INCONCLUSIVE


def test_only_the_old_run_sees_the_fix_and_the_tests_together(check, monkeypatch):
    # The isolation claim rests on this. It passes today and must keep passing.
    actual = Sandbox._run

    def guarded(self, files, request):
        together = files.get("subject.py") == FIXED_PRICE and any(
            path.startswith("tests/") for path in files
        )
        assert not together or set(request) == {"paths"}
        return actual(self, files, request)

    monkeypatch.setattr(Sandbox, "_run", guarded)
    check(make_task(PRICE, "self.assertEqual(price(120), 108)"), FIXED_PRICE)


def test_a_test_may_change_an_answer_without_affecting_the_next_call(check):
    source = "def tags(count):\n    return ['a'] * count if count > 1 else []\n"
    task = make_task(
        source,
        "first = tags(2)\nfirst.append('b')\nself.assertEqual(tags(2), ['a', 'a'])",
        function="tags",
        args=[1],
        expected=["a"],
    )
    check(task, source.replace("> 1", "> 0"))
