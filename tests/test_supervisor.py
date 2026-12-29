"""Replay a real bundle through the Go supervisor, with the run database out of reach."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from openfix import demo, engine
from openfix.audit import Trust
from openfix.store import Phase, Store

RUNTIME = os.environ.get("OPENFIX_RUNTIME")
SUPERVISOR = os.environ.get("OPENFIX_REPLAY")
IMAGE = os.environ.get("OPENFIX_REPLAY_IMAGE")

pytestmark = pytest.mark.skipif(
    not (RUNTIME and SUPERVISOR), reason="set OPENFIX_REPLAY to the built supervisor"
)


@pytest.fixture(scope="module")
def sealed(tmp_path_factory):
    root = tmp_path_factory.mktemp("sealed")
    store = Store(root / "home", Trust(root / "trust"))
    task = demo.task_named("discount")
    run = engine.solve(
        store, demo.LocalBroker(store, task).queue().id, demo.fake(task), Path(RUNTIME)
    ).run
    assert run.phase == Phase.REVIEW
    return Path(shutil.copy(store.bundle(run.id), root / "received.tar.gz")), run.evidence


@pytest.fixture(
    params=[
        "wasi",
        pytest.param(
            "gvisor",
            marks=pytest.mark.skipif(not IMAGE, reason="set OPENFIX_REPLAY_IMAGE on a gVisor host"),
        ),
    ]
)
def replay(request):
    openfix = Path(sys.executable).with_name("openfix")
    isolation = (
        ["-image", IMAGE]
        if request.param == "gvisor"
        else ["-openfix", str(openfix), "-runtime", str(Path(RUNTIME).resolve())]
    )

    def call(bundle, digest):
        return subprocess.run(
            [SUPERVISOR, *isolation, "-digest", digest, str(bundle)],
            capture_output=True,
            text=True,
            timeout=240,
        )

    return call


def test_supervisor_repeats_the_signed_checks(sealed, replay):
    bundle, digest = sealed
    result = replay(bundle, digest)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["verified"] is True and report["manifest"] == digest
    assert report["test"] == demo.scope_for(demo.task_named("discount")).test_id
    assert report["regressions"] == 2


def test_supervisor_refuses_another_digest_and_changed_bytes(sealed, replay, tmp_path):
    bundle, digest = sealed
    changed = tmp_path / "changed.tar.gz"
    changed.write_bytes(bundle.read_bytes() + b"x")
    for path, expected, reason in [
        (bundle, "0" * 64, "Evidence digest changed"),
        (changed, digest, "Oversized, truncated or concatenated evidence archive"),
    ]:
        result = replay(path, expected)
        assert result.returncode == 1 and result.stdout == ""
        assert reason in result.stderr
