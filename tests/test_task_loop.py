import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from openfix.agent import run_agent
from openfix.attempt import grade, solve
from openfix.known_fix import Task
from openfix.model import Gateway

REPRODUCE = """python - <<'PY'
import param
calls = []
def compute(n):
    calls.append(n)
    return dict(x=n, y=n * 2)
source = param.rx(1)
shared = param.rx(compute)(source)
x = shared.rx.pipe(lambda d: d["x"])
y = shared.rx.pipe(lambda d: d["y"])
assert (x.rx.value, y.rx.value) == (1, 2)
calls.clear()
source.rx.value = 3
assert (x.rx.value, y.rx.value) == (3, 6)
assert calls == [3], calls
PY"""

EDIT = """python - <<'PY'
from pathlib import Path
path = Path('param/reactive.py')
src = path.read_text()
start = src.index('    def _resolve_accessor(self):')
end = src.index('        # This is executed', start)
src = src[:start] + '''    def _resolve_accessor(self, *, copy=False):
        if not self._method:
            return self._clone(copy=True) if copy else self
''' + src[end:]
attr = '            new = self._resolve_accessor()'
assert src.count(attr) == 1
path.write_text(src.replace(attr, '            new = self._resolve_accessor(copy=True)'))
PY"""


def test_scripted_repair_in_gvisor(tmp_path):
    if "OPENFIX_ATTEMPT_OUT" not in os.environ and (
        not os.environ.get("OPENFIX_TASK_IMAGE")
        or Path(os.getenv("TASK", "")).stem != "holoviz__param-1117"
    ):
        pytest.skip("set OPENFIX_TASK_IMAGE to the Param debugging image on a gVisor host")
    supervisor = os.environ["OPENFIX_REPLAY"]
    image = os.environ["OPENFIX_TASK_IMAGE"]
    task = Task.model_validate_json(Path(os.environ["TASK"]).read_bytes())
    assert task.id == "holoviz__param-1117"
    out = Path(os.environ.get("OPENFIX_ATTEMPT_OUT", tmp_path))
    out.mkdir(parents=True, exist_ok=True)
    gateway = Mock(spec=Gateway)
    commands = [REPRODUCE, EDIT, REPRODUCE, "git diff --check"]
    gateway.chat.side_effect = [f"```bash\n{cmd}\n```" for cmd in commands] + ["DONE"]
    gateway.usage.return_value = []

    assert solve(supervisor, image, task, gateway, run_agent, out) is None
    history = json.loads((out / "history.json").read_text())
    assert history[1]["content"] == task.issue
    assert "AssertionError: [3, 3]" in history[3]["content"]
    assert all("exit 0" in history[i]["content"] for i in (5, 7, 9))
    assert history[-1]["content"] == "DONE"
    contents = "\n".join(message["content"] for message in history)
    assert task.fix not in contents and task.test_patch not in contents
    assert all(test not in contents for test in task.fail_to_pass)
    assert "param/reactive.py" in (out / "change.diff").read_text()
    assert grade(supervisor, image, task, out) == ("fixed", [])
    assert json.loads((out / "result.json").read_text())["results"].items() >= task.fixed.items()
