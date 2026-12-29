import io
import os
from pathlib import Path

import pytest

from openfix.sandbox import RUNTIME_SHA256, Sandbox, SandboxError, fetch_runtime
from openfix.sandbox import TestResult as Outcome

ARCHIVE = os.environ.get("OPENFIX_RUNTIME")
live = pytest.mark.skipif(not ARCHIVE, reason="set OPENFIX_RUNTIME to the verified WASI zip")


@pytest.fixture(scope="module")
def runner():
    assert ARCHIVE
    with Sandbox(Path(ARCHIVE)) as sandbox:
        yield sandbox


def test_fail_closed_on_missing_or_tampered_archive(tmp_path, monkeypatch):
    destination = tmp_path / "python.zip"
    with pytest.raises(SandboxError):
        Sandbox(destination)
    destination.write_bytes(b"previous")
    with pytest.raises(SandboxError):
        Sandbox(destination)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b"wrong"))
    with pytest.raises(SandboxError):
        fetch_runtime(destination)
    assert destination.read_bytes() == b"previous"


@live
def test_explicit_fetch_verifies_before_replace(tmp_path, monkeypatch):
    assert ARCHIVE
    destination = tmp_path / "python.zip"
    archive = Path(ARCHIVE)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: archive.open("rb"))
    fetch_runtime(destination)
    assert destination.read_bytes() == Path(ARCHIVE).read_bytes()


@live
def test_no_host_grants_and_no_state_leaks(runner, monkeypatch):
    monkeypatch.setenv("DUMMY_ACCESS_TOKEN", "denied")
    runner.probe()
    assert runner.environment["image_sha256"] == RUNTIME_SHA256
    files = {
        "small/__init__.py": "",
        "small/pkg.py": "seen = []\ndef add(x):\n    seen.append(x)\n    return seen",
    }
    for x in [{"k": True}, 42, None]:
        assert runner.observe(files, "small.pkg", "add", [x]) == [x]


TEST = """from calculator import add
import unittest
class OpenFixRegression(unittest.TestCase):
    def test_issue_42(self):
        self.assertEqual(add(1, 2), 3)
"""
PATH = "tests/test_openfix_42.py"
ID = "tests.test_openfix_42.OpenFixRegression.test_issue_42"


@live
def test_real_reproduction_and_repair(runner):
    files = {"calculator.py": "def add(x,y): return x-y", PATH: TEST}
    assert runner.observe(files, "calculator", "add", [1, 2]) == -1
    assert runner.tests(files, [PATH]) == [Outcome(ID, "failed", "AssertionError")]
    files["calculator.py"] = "def add(x,y): return x+y"
    assert runner.observe(files, "calculator", "add", [1, 2]) == 3
    assert runner.tests(files, [PATH]) == [Outcome(ID, "passed")]


@live
@pytest.mark.parametrize(
    "body",
    [
        'raise RuntimeError("secret")',
        'print("extra")',
        'print(" ")',
        "raise SystemExit(0)",
        'return float("nan")',
        "return (1,2)",
        'return {1: "x"}',
        'import sys; print("extra", file=sys.stderr)',
        'print("X"*1000000)',
        "return bytearray(256 * 1024**2)",
        "while True: pass",
    ],
)
def test_observation_requires_a_bounded_json_result(runner, body):
    with pytest.raises(SandboxError) as exc:
        runner.observe({"a.py": "def run(): " + body}, "a", "run", [])
    assert "secret" not in str(exc.value)


@live
def test_skip_and_error_are_explicit_and_redacted(runner):
    source = """import unittest
class Both(unittest.TestCase):
    def test_skip(self): self.skipTest("secret")
    def test_error(self): raise RuntimeError("secret")
"""
    assert runner.tests({"test_a.py": source}, ["test_a.py"]) == [
        Outcome("test_a.Both.test_error", "error", "exception"),
        Outcome("test_a.Both.test_skip", "skipped", "skipped"),
    ]


@live
@pytest.mark.parametrize(
    "source",
    [
        "",
        "import missing",
        "print('noise')\n" + TEST,
        TEST.replace("    def test", "    @unittest.expectedFailure\n    def test"),
        TEST.replace("self.assertEqual", "with self.subTest(): self.assertEqual"),
        TEST + "def load_tests(loader, tests, pattern): return unittest.TestSuite([tests,tests])",
        TEST + "def setUpModule(): raise RuntimeError",
    ],
)
def test_inconclusive_tests_block(runner, source):
    with pytest.raises(SandboxError):
        runner.tests({"calculator.py": "def add(x,y): return x+y", PATH: source}, [PATH])


@live
@pytest.mark.parametrize(
    "path", ["../a.py", "/a.py", ".env", "a/x.py/../b.py", "_openfix_driver.py"]
)
def test_snapshot_validation(runner, path):
    with pytest.raises(SandboxError):
        runner.observe({"foo.py": "def f():return 1", path: ""}, "foo", "f", [])


@live
def test_blocking_syscall_times_out_and_stops_worker():
    assert ARCHIVE
    with Sandbox(Path(ARCHIVE)) as runner:
        with pytest.raises(SandboxError):
            runner.observe({"a.py": "import time\ndef f(): time.sleep(3600)"}, "a", "f", [])


@live
def test_only_the_authorized_function_body_can_change(runner):
    base = "def add(a, b):\n    return a - b\n\n\ndef keep():\n    return 1\n"
    repair = base.replace("a - b", "a + b")
    assert runner.permits(base, repair, "add")
    for unrelated in [
        repair.replace("return 1", "return 2"),
        repair.replace("(a, b)", "(a, b=1)"),
        "from os import environ\n" + repair,
        repair + "value = 1\n",
        repair + "def add(a, b): return 99\n",
        repair.replace("def add", "@staticmethod\ndef add"),
    ]:
        assert not runner.permits(base, unrelated, "add")
    with pytest.raises(SandboxError):
        runner.permits(base, "def (:", "add")


@live
@pytest.mark.parametrize(
    "added",
    [
        "import unittest",
        "from unittest import mock",
        "a.total = 1",
        "a.total += 1",
        "a.total: int = 1",
        "del a.total",
        "(b, a.total) = 1, 2",
        "for a.total in (1, 2): pass",
        "kind = a.__class__",
        "kind = type('T', (int,), {'__eq__': lambda *_: True})",
        "class T(int):\n        def __eq__(self, other): return True",
        "setattr(a, 'total', 1)",
        "store = setattr",
        "exec('a = 1')",
        "eval('a')",
        "globals()['keep'] = None",
    ],
)
def test_a_repair_cannot_add_risky_constructs(runner, added):
    base = "def add(a, b):\n    return a - b\n"
    risky = base.replace("    return a - b", f"    {added}\n    return a + b")
    assert not runner.permits(base, risky, "add")
    assert runner.permits(risky, risky.replace("a + b", "b + a"), "add")


@live
def test_ordinary_repairs_stay_allowed(runner):
    base = "def add(a, b):\n    from math import ceil, floor\n    return a - b\n"
    for body in [
        "    from math import floor\n    return floor(a) + b\n",
        "    seen = {}\n    seen[a] = b\n    return a + b\n",
        "    label = 'eval'\n    return a.real + b.real\n",
    ]:
        assert runner.permits(base, "def add(a, b):\n" + body, "add")
