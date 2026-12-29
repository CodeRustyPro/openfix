import json
import os
import re
from pathlib import Path

import pytest

from openfix import known_fix
from openfix.container import Completed, Container
from openfix.domain import Refused
from openfix.known_fix import Task, check_image, problems, statuses

SUPERVISOR = os.environ.get("OPENFIX_REPLAY", "")
IMAGE = os.environ.get("OPENFIX_TASK_IMAGE", "")
TASKS = sorted((Path(__file__).parents[1] / "tasks").glob("*.json"))

OUTPUT = """tests/t.py FF.                         [100%]
==================================== PASSES ====================================
PASSED tests/t.py::printed_by_a_test
=========================== short test summary info ============================
PASSED tests/t.py::test_old[a - b]
FAILED tests/t.py::test_new - assert 2 == 1
ERROR tests/t.py::test_setup - RuntimeError
========================= 1 failed, 1 passed, 1 error in 0.10s =========================
"""


@pytest.mark.parametrize("path", TASKS, ids=lambda path: path.stem)
def test_task_is_pinned_and_attributed(path):
    task = Task.model_validate_json(path.read_bytes())
    assert re.fullmatch(r"[a-z0-9._/-]+@sha256:[0-9a-f]{64}", task.base_image)
    assert re.fullmatch(r"[0-9a-f]{40}", task.base_commit)
    assert task.source.startswith("https://github.com/") and task.license
    assert task.fail_to_pass and not set(task.fail_to_pass) & set(task.pass_to_pass)


def test_only_the_final_summary_counts():
    assert statuses(OUTPUT) == {
        "tests/t.py::test_old[a - b]": "PASSED",
        "tests/t.py::test_new": "FAILED",
        "tests/t.py::test_setup": "ERROR",
    }
    assert statuses("PASSED tests/t.py::test_new\nKilled") == {}


def test_junit_results_are_read_like_the_benchmark_reads_them():
    output = """tests/t.py::test_new FAILED
<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" tests="5">
<testcase classname="tests.t" name="test_old[a &lt; b]" time="0.1" />
<testcase classname="tests.t.Case" name="test_new" time="0.1"><failure message="x">no</failure>
</testcase><testcase classname="" name="tests.broken"><error message="y">import</error></testcase>
<testcase classname="tests.t" name="test_later"><skipped message="z"></skipped></testcase>
<testcase classname="tests.t" name="test_noisy"><system-out>&lt;failure</system-out></testcase>
</testsuite></testsuites>"""
    assert statuses(output) == {
        "tests.t test_old[a &lt; b]": "PASSED",
        "tests.t.Case test_new": "FAILED",
        "tests.broken": "ERROR",
        "tests.t test_later": "SKIPPED",
        "tests.t test_noisy": "PASSED",
    }


def test_every_listed_test_must_behave_as_expected():
    expected = {"new": "PASSED", "old": "PASSED"}
    assert problems("after", expected | {"unlisted": "FAILED"}, expected) == []
    assert problems("after", {"new": "PASSED", "old": "ERROR"}, expected) == [
        "after the fix, old should be PASSED but was ERROR"
    ]
    assert len(problems("after", {}, expected)) == 2


def test_unfinished_junit_case_does_not_count_as_a_pass():
    output = """<testsuite><testcase classname="pkg" name="first" />
<testcase classname="pkg" name="second">"""
    assert statuses(output) == {"pkg first": "PASSED"}


@pytest.mark.parametrize("baseline", [None, "SKIPPED", "ERROR", "PASSED", "FAILED"])
def test_known_fix_requires_observed_target_failures(monkeypatch, tmp_path, baseline):
    path = next(p for p in TASKS if p.stem == "music-assistant__server-6213")
    task = Task.model_validate_json(path.read_bytes())
    monkeypatch.setattr(
        "sys.argv",
        ["known_fix", str(path), "--supervisor", "s", "--image", "i", "--out", str(tmp_path)],
    )

    def run_tests(supervisor, image, task, fix):
        status = "PASSED" if fix else baseline
        if not status:
            return Completed(127, False, "pytest not found", 0)
        output = "short test summary info\n" + "".join(
            f"{status} {test}\n" for test in task.fail_to_pass
        )
        return Completed(int(status == "FAILED"), False, output, 0)

    monkeypatch.setattr(known_fix, "run_tests", run_tests)
    assert known_fix.main() == (baseline != "FAILED")
    record = json.loads((tmp_path / "result.json").read_text())
    assert len(record["problems"]) == (0 if baseline == "FAILED" else len(task.fail_to_pass))


@pytest.fixture
def container():
    if not IMAGE:
        pytest.skip("set OPENFIX_TASK_IMAGE on a gVisor host")
    with Container(SUPERVISOR, IMAGE) as started:
        yield started


def test_normal_user_can_edit_and_edits_last_for_one_attempt(container):
    assert container.run("id", "-u").output == "65534\n"
    before = container.run("git", "status", "--short").output
    tracked = container.run("sh", "-c", "git ls-files '*.py' | head -1").output.strip()
    assert (
        container.run("sh", "-c", 'echo changed > "$0"; echo new > new-file', tracked).output == ""
    )
    assert container.run("cat", tracked, "new-file").output == "changed\nnew\n"
    after = container.run("git", "status", "--short").output
    assert tracked in after and "new-file" in after
    with Container(SUPERVISOR, IMAGE) as another:
        assert another.run("git", "status", "--short").output == before


def test_image_never_holds_later_commits(container):
    task = Task.model_validate_json(Path(os.environ["TASK"]).read_bytes())
    check_image(container, task)
    later = "git -c user.name=a -c user.email=a@b commit-tree -p HEAD -m later HEAD^{tree}"
    assert container.run("sh", "-c", later).exit_code == 0
    with pytest.raises(Refused, match="newer"):
        check_image(container, task)


def test_long_output_is_cut_and_the_container_kept(container):
    done = container.run("sh", "-c", "echo first; seq 400000; echo last; exit 3")
    assert done.truncated and done.exit_code == 3 and not done.timed_out
    assert done.output.startswith("first\n1\n") and done.output.endswith("400000\nlast\n")
    assert container.run("echo", "still here").output == "still here\n"


def test_timeout_kills_everything_the_command_started(container):
    running = "cat /proc/[0-9]*/cmdline | tr '\\0' ' '"
    command = "echo kept > kept; setsid sleep 1111 & sleep 2222"
    done = container.run("sh", "-c", command, timeout=5)
    assert done.timed_out and done.seconds < 30
    left = container.run("sh", "-c", running)
    assert left.exit_code == 0 and "sleep 3600" in left.output
    assert "1111" not in left.output and "2222" not in left.output
    assert container.run("cat", "kept").output == "kept\n"


def test_container_has_no_network(container):
    done = container.run("timeout", "5", "bash", "-c", "echo > /dev/tcp/1.1.1.1/443")
    assert done.exit_code == 1 and "unreachable" in done.output
