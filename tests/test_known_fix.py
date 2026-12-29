import os
import re
from pathlib import Path

import pytest

from openfix.container import Container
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


def test_every_listed_test_must_behave_as_expected():
    expected = {"new": "PASSED", "old": "PASSED"}
    assert problems("after", expected | {"unlisted": "FAILED"}, expected) == []
    assert problems("after", {"new": "PASSED", "old": "ERROR"}, expected) == [
        "after the fix, old should be PASSED but was ERROR"
    ]
    assert len(problems("after", {}, expected)) == 2


@pytest.fixture
def container():
    if not IMAGE:
        pytest.skip("set OPENFIX_TASK_IMAGE on a gVisor host")
    with Container(SUPERVISOR, IMAGE) as started:
        yield started


def test_normal_user_can_edit_and_edits_last_for_one_attempt(container):
    assert container.run("id", "-u").output == "65534\n"
    write = "echo changed > /testbed/README.md && echo new > /testbed/param/new.py"
    assert container.run("sh", "-c", write).exit_code == 0
    assert container.run("cat", "README.md", "param/new.py").output == "changed\nnew\n"
    assert "README.md" in container.run("git", "status", "--short").output
    with Container(SUPERVISOR, IMAGE) as another:
        assert another.run("git", "status", "--short").output == ""


def test_image_never_holds_later_commits(container):
    task = Task.model_validate_json(TASKS[0].read_bytes())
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
    connect = "import socket; socket.create_connection(('1.1.1.1', 443), timeout=5)"
    done = container.run("python", "-c", connect)
    assert done.exit_code == 1 and "OSError" in done.output
