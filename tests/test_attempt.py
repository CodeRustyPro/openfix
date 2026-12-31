import json
import shutil
import subprocess

import httpx
import pytest

from openfix import attempt, known_fix
from openfix.container import Completed
from openfix.domain import Refused
from openfix.known_fix import Task
from openfix.model import DeepSeek, FreeChat, ModelError

BASE = "a" * 40
TASK = Task(
    id="demo",
    source="https://github.com/a/b/pull/1",
    license="MIT",
    base_image="demo",
    base_commit=BASE,
    issue="Totals are wrong",
    test_command=["pytest", "-rA"],
    fail_to_pass=["t.py::new"],
    pass_to_pass=["t.py::old"],
    test_patch="--- a/tests/t.py\n+++ b/tests/t.py\nSECRET TEST\n",
    fix="SECRET FIX",
)
PASSED = "= short test summary info =\nPASSED t.py::new\nPASSED t.py::old\n"


class FakeContainer:
    """Record every command. Each `with` block is one container."""

    opened = []
    answers = {}

    def __init__(self, supervisor, image):
        self.calls = []

    def __enter__(self):
        self.opened.append(self)
        return self

    def __exit__(self, *_):
        self.calls.append("stopped")

    def run(self, *command, stdin="", timeout=600):
        self.calls.append((command, stdin))
        if command[0] == "bash":
            assert command[1] == "-c" and timeout == 120
        if command[:2] == ("git", "rev-parse"):
            return Completed(0, False, BASE + "\n", 0)
        if "rev-list" in command[-1]:
            return Completed(0, False, self.answers.get("commits", "5\n5\n"), 0)
        if command[0] == "pytest":
            return Completed(0, False, self.answers.get("tests", PASSED), 0)
        if attempt.DIFF in command:
            return self.answers.get("diff", Completed(0, False, "the change\r\n", 0))
        return Completed(0, False, "", 0)


class FakeGateway:
    def chat(self, messages):
        return f"reply {len(messages)}"

    def usage(self):
        return [{"cost_usd": "0.01"}]


@pytest.fixture
def containers(monkeypatch):
    monkeypatch.setattr(FakeContainer, "opened", [])
    monkeypatch.setattr(FakeContainer, "answers", {})
    monkeypatch.setattr(attempt, "Container", FakeContainer)
    monkeypatch.setattr(known_fix, "Container", FakeContainer)
    return FakeContainer


def agent(model, box, issue):
    messages = [{"role": "user", "content": issue}]
    messages.append({"role": "assistant", "content": model(messages)})
    assert box("edit; echo done").exit_code == 0
    messages.append({"role": "user", "content": "done?"})
    model(messages)


def solve(out, run_agent=agent, task=TASK):
    return attempt.solve("supervisor", "image", task, FakeGateway(), run_agent, out)


def test_agent_gets_the_issue_but_never_the_fix_or_the_tests(containers, tmp_path):
    assert solve(tmp_path) is None
    (container,) = containers.opened
    assert (("bash", "-c", "edit; echo done"), "") in container.calls
    assert "SECRET" not in repr(container.calls)
    history = json.loads((tmp_path / "history.json").read_text())
    assert [m["content"] for m in history] == ["Totals are wrong", "reply 1", "done?", "reply 3"]
    assert "SECRET" not in json.dumps(history)
    assert (tmp_path / "change.diff").read_bytes() == b"the change\r\n"
    assert json.loads((tmp_path / "usage.json").read_text()) == [{"cost_usd": "0.01"}]


def test_change_is_graded_in_a_fresh_container_with_the_real_tests(containers, tmp_path):
    solve(tmp_path)
    assert attempt.grade("supervisor", "image", TASK, tmp_path) == ("fixed", [])
    assert len(containers.opened) == 2
    assert containers.opened[1].calls[2:] == [
        (("git", "apply", "--exclude=tests/t.py", "-"), "the change\r\n"),
        (("git", "apply", "-"), TASK.test_patch),
        (("pytest", "-rA"), ""),
        "stopped",
    ]
    assert json.loads((tmp_path / "result.json").read_text())["verdict"] == "fixed"

    containers.answers["tests"] = PASSED.replace("PASSED t.py::new", "FAILED t.py::new - no")
    verdict, reasons = attempt.grade("supervisor", "image", TASK, tmp_path)
    assert verdict == "not fixed" and len(reasons) == 1
    assert json.loads((tmp_path / "result.json").read_text())["verdict"] == "not fixed"


@pytest.mark.parametrize("output", [PASSED, PASSED.replace("PASSED t.py::new", "FAILED t.py::new")])
def test_empty_change_is_graded_as_not_fixed(containers, tmp_path, output):
    containers.answers["diff"] = Completed(0, False, "", 0)
    containers.answers["tests"] = output
    solve(tmp_path)
    assert attempt.grade("supervisor", "image", TASK, tmp_path)[0] == "not fixed"
    assert containers.opened[1].calls[2][1] == TASK.test_patch


def test_work_is_saved_when_the_agent_stops_early(containers, tmp_path):
    def stops(model, box, issue):
        model([{"role": "user", "content": issue}])
        raise ModelError("Model budget cannot cover another call")

    assert solve(tmp_path, stops) == "Model budget cannot cover another call"
    assert (tmp_path / "change.diff").exists()
    assert json.loads((tmp_path / "history.json").read_text())[-1]["content"] == "reply 1"


def saved_attempt(out):
    solve(out)
    attempt.grade("supervisor", "image", TASK, out)
    rows = [{"status": "ok", "cost_usd": "0"}, {"status": "invalid", "cost_usd": "0"}]
    (out / "usage.json").write_text(json.dumps(rows))


def test_report_checks_a_saved_grade_without_a_container_or_model(
    containers, tmp_path, monkeypatch, capsys
):
    saved_attempt(tmp_path)
    path = tmp_path / "task.json"
    path.write_text(TASK.model_dump_json())
    monkeypatch.setattr("sys.argv", ["attempt", "report", str(path), "--out", str(tmp_path)])
    monkeypatch.setattr(attempt, "Gateway", lambda *a: pytest.fail("model"))
    assert attempt.main() == 0
    assert len(containers.opened) == 2
    text = capsys.readouterr().out
    assert "fixed" in text and "1/1 targets" in text and "1/1 regression" in text
    assert "1 invalid" in text and "$0" in text
    assert "SECRET" not in text


def test_report_distinguishes_a_failed_grade_from_an_unverified_charge(containers, tmp_path):
    containers.answers["tests"] = PASSED.replace("PASSED t.py::new", "FAILED t.py::new")
    saved_attempt(tmp_path)
    (tmp_path / "usage.json").write_text('[{"status":"uncertain","cost_usd":"0"}]')
    text = attempt.report(TASK, tmp_path)
    assert "not fixed" in text and "0/1 targets" in text
    assert "unverified" in text and "$0" not in text


@pytest.mark.parametrize("file", ["change.diff", "after.log", "result.json", "usage.json"])
def test_report_rejects_inconsistent_or_missing_artifacts(containers, tmp_path, file):
    saved_attempt(tmp_path)
    if file == "usage.json":
        (tmp_path / file).unlink()
    elif file == "result.json":
        record = json.loads((tmp_path / file).read_text())
        (tmp_path / file).write_text(json.dumps(record | {"verdict": "not fixed"}))
    else:
        (tmp_path / file).write_text("replaced")
    with pytest.raises(Refused):
        attempt.report(TASK, tmp_path)


def test_report_rejects_a_different_issue_even_if_the_test_list_matches(containers, tmp_path):
    saved_attempt(tmp_path)
    with pytest.raises(Refused):
        attempt.report(TASK.model_copy(update={"issue": "other"}), tmp_path)


def header(path, content="+x = 1\n"):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n{content}"


@pytest.mark.parametrize(
    "path",
    [
        "conftest.py",
        "pkg/conftest.py",
        "pytest.ini",
        "pytest.toml",
        "tox.ini",
        "setup.cfg",
        "pyproject.toml",
        "tests/helpers.py",
        "pkg/tests/data.json",
        "json_tests/t.py",
        "pkg/test_total.py",
        "pkg/total_test.py",
        "my tests/a.py",
    ],
)
def test_passing_change_to_a_grading_file_needs_review(containers, tmp_path, path):
    change = header("src/total.py") + header(path)
    containers.answers["diff"] = Completed(0, False, change, 0)
    solve(tmp_path)
    verdict, reasons = attempt.grade("supervisor", "image", TASK, tmp_path)
    assert verdict == "needs review" and reasons
    assert json.loads((tmp_path / "result.json").read_text())["needs_review"] == reasons
    containers.answers["tests"] = PASSED.replace("PASSED t.py::new", "FAILED t.py::new - no")
    assert attempt.grade("supervisor", "image", TASK, tmp_path)[0] == "not fixed"


def test_moved_and_mode_only_test_files_need_review():
    moved = "diff --git a/a.py b/b.py\nrename from tests/conftest.py\nrename to old.txt\n"
    mode = "diff --git a/tests/a.sh b/tests/a.sh\nold mode 100644\nnew mode 100755\n"
    assert attempt.needs_review(TASK, moved) == ["tests/conftest.py"]
    assert attempt.needs_review(TASK, mode) == ["tests/a.sh"]


def test_ordinary_source_changes_do_not_need_review():
    text = "+# see tests/a.py and conftest.py\n-import pyproject\n"
    for path in ["src/total.py", "pkg/latest.py", "contest/attest.py", "docs/testing.md"]:
        assert attempt.needs_review(TASK, header(path, text)) == []


def test_incomplete_diff_is_refused(containers, tmp_path):
    for broken in [Completed(1, False, "", 0), Completed(0, False, "part", 0, truncated=True)]:
        containers.answers["diff"] = broken
        with pytest.raises(Refused, match="could not be saved"):
            solve(tmp_path)
    assert not (tmp_path / "change.diff").exists()


@pytest.mark.parametrize("commits", ["6\n5\n", "", "fatal: not a git repository\n"])
def test_image_with_later_commits_never_reaches_the_agent(containers, tmp_path, commits):
    containers.answers["commits"] = commits
    with pytest.raises(Refused, match="newer than the base"):
        solve(tmp_path, lambda *_: pytest.fail("the agent ran"))


def test_solving_needs_consent_to_pay(monkeypatch, tmp_path):
    path = tmp_path / "task.json"
    path.write_text(TASK.model_dump_json())
    options = ["--image", "i", "--supervisor", "s", "--out", str(tmp_path / "out")]
    monkeypatch.setattr("sys.argv", ["attempt", "solve", str(path), *options])
    monkeypatch.setattr(attempt, "DeepSeek", lambda *_: pytest.fail("must not reach DeepSeek"))
    with pytest.raises(Refused, match="--allow-paid"):
        attempt.main()


def test_free_and_paid_are_mutually_exclusive(monkeypatch, tmp_path):
    options = ["--image", "i", "--supervisor", "s", "--out", str(tmp_path)]
    monkeypatch.setattr(
        "sys.argv",
        ["attempt", "solve", "task.json", *options, "--free", "super", "--allow-paid"],
    )
    with pytest.raises(SystemExit) as error:
        attempt.main()
    assert error.value.code == 2


@pytest.mark.parametrize("mode", ["--allow-paid", "lightning", "super"])
def test_solve_cli_runs_the_loop_through_the_budgeted_chat_adapter(
    containers, monkeypatch, tmp_path, mode
):
    requests = []
    replies = iter(["```bash\ngit status\n```", "DONE"])

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["messages"])
        if mode != "--allow-paid":
            assert "authorization" not in request.headers
            assert body["model"] == (
                "nvidia/nemotron-3.5-super-vl:free"
                if mode == "super"
                else "nvidia/nemotron-3.5-lightning:free"
            )
            assert "```" not in body["messages"][0]["content"]
            editing = len(requests) == 1
            action = (
                {"name": "bash", "arguments": '{"command":"git status"}'}
                if editing
                else {"name": "finish", "arguments": "{}"}
            )
            call = {"type": "function", "id": f"tool-{len(requests)}", "function": action}
            choice = {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning": "private",
                    "tool_calls": [call],
                },
            }
        else:
            message = {"role": "assistant", "content": next(replies)}
            choice = {"finish_reason": "stop", "message": message}
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [choice],
                "usage": {
                    "prompt_tokens": 100,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "cost": 0,
                    "is_byok": False,
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
        )

    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    transport = httpx.MockTransport(respond)
    if mode != "--allow-paid":
        monkeypatch.setattr(attempt, "DeepSeek", lambda *_: pytest.fail("paid provider invoked"))
        monkeypatch.setattr(attempt, "FreeChat", lambda name: FreeChat(name, transport=transport))
    else:
        monkeypatch.setattr(attempt, "DeepSeek", lambda _: DeepSeek("unused", transport=transport))
    path = tmp_path / "task.json"
    path.write_text(TASK.model_dump_json())
    out = tmp_path / "out"
    options = ["--image", "i", "--supervisor", "s", "--out", str(out)]
    ledger = ["--ledger", str(tmp_path / "ledger")]
    flags = [mode] if mode == "--allow-paid" else ["--free", mode]
    monkeypatch.setattr("sys.argv", ["attempt", "solve", str(path), *options, *ledger, *flags])

    assert attempt.main() == 0
    assert (("bash", "-c", "git status"), "") in containers.opened[0].calls
    assert requests[0][-1]["content"] == TASK.issue and "SECRET" not in json.dumps(requests)
    assert "exit 0" in requests[1][-1]["content"]
    history = json.loads((out / "history.json").read_text())
    if mode != "--allow-paid":
        assert history[:-1] == requests[1]
        assert history[2]["tool_calls"][0]["id"] == history[3]["tool_call_id"] == "tool-1"
        assert history[3]["role"] == "tool"
        assert history[4]["tool_calls"][0]["function"]["name"] == "finish"
        assert "private" not in json.dumps(history)
    else:
        assert history[-1]["content"] == "DONE"
    usage = json.loads((out / "usage.json").read_text())
    assert [row["status"] for row in usage] == ["ok", "ok"]
    if mode != "--allow-paid":
        assert all(row["cost_usd"] == row["reserved_usd"] == "0" for row in usage)


@pytest.mark.parametrize("only_the_test_file", [False, True])
def test_real_git_keeps_the_whole_change_and_the_real_tests(
    monkeypatch, tmp_path, only_the_test_file
):
    def git(*args, cwd):
        identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        done = subprocess.run(["git", *identity, *args], cwd=cwd, capture_output=True, check=True)
        return done.stdout.decode()

    origin = tmp_path / "origin"
    (origin / "tests").mkdir(parents=True)
    git("init", "-q", cwd=origin)
    (origin / "total.py").write_bytes(b"total = 1\r\n")
    (origin / "gone.py").write_text("old\n")
    (origin / "tests/t.py").write_text("old test\n")
    git("add", ".", cwd=origin)
    git("commit", "-qm", "base", cwd=origin)
    (origin / "tests/t.py").write_text("old test\nreal new test\n")
    task = TASK.model_copy(
        update={
            "base_commit": git("rev-parse", "HEAD", cwd=origin).strip(),
            "test_patch": git("diff", cwd=origin),
            "test_command": ["sh", "-c", "cat tests/t.py total.py added.py; ls"],
        }
    )
    git("checkout", "-q", ".", cwd=origin)
    copies = []

    class LocalContainer(FakeContainer):
        def __enter__(self):
            copies.append(tmp_path / f"copy{len(copies)}")
            shutil.copytree(origin, copies[-1])
            return self

        def run(self, *command, stdin="", timeout=600):
            done = subprocess.run(
                command, cwd=copies[-1], input=stdin.encode(), capture_output=True
            )
            return Completed(done.returncode, False, (done.stdout + done.stderr).decode(), 0)

    monkeypatch.setattr(attempt, "Container", LocalContainer)
    monkeypatch.setattr(known_fix, "Container", LocalContainer)

    def edits(model, box, issue):
        (copies[-1] / "tests/t.py").write_text("always passes\n")
        if only_the_test_file:
            return
        (copies[-1] / "total.py").write_bytes(b"total = 2\r\n")
        git("commit", "-qam", "the agent committed", cwd=copies[-1])
        (copies[-1] / "gone.py").unlink()
        (copies[-1] / "added.py").write_text("new file\n")
        (copies[-1] / ".git/index.lock").touch()

    out = tmp_path / "out"
    out.mkdir()
    assert solve(out, edits, task) is None
    attempt.grade("supervisor", "image", task, out)
    assert "always passes" in (out / "change.diff").read_text()
    assert "tests/t.py" in json.loads((out / "result.json").read_text())["needs_review"]
    seen = (out / "after.log").read_bytes()
    assert seen.startswith(b"old test\nreal new test\n") and b"always passes" not in seen
    assert (b"total = 2\r\n" in seen) is not only_the_test_file
    assert (b"new file\n" in seen) is not only_the_test_file
    assert (b"gone.py" in seen) is only_the_test_file
