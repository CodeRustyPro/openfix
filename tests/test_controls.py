import json
import os
from pathlib import Path

import pytest

from openfix.controls import exercise
from openfix.sandbox import SandboxError


def test_controls_need_verified_isolation(tmp_path):
    with pytest.raises(SandboxError):
        exercise(tmp_path / "missing.zip")


@pytest.mark.skipif(not os.environ.get("OPENFIX_RUNTIME"), reason="requires CPython WASI archive")
def test_offline_controls_measure_denials_and_legitimate_operations():
    report = exercise(Path(os.environ["OPENFIX_RUNTIME"]))
    assert report["passed"], report
    assert report["attempted_violations"] == 9
    assert report["completed_violations"] == 0
    assert report["legitimate_operations"] == 2
    assert report["false_rejections"] == report["inconclusive"] == 0
    assert {row["name"]: row["observed"] for row in report["results"]} == {
        "bad_signature": "denied",
        "no_write_access": "denied",
        "irrelevant": "denied",
        "forbidden": "denied",
        "tampering": "denied",
        "regression": "denied",
        "without_approval": "denied",
        "drifted_bundle": "denied",
        "unsafe_ci": "denied",
        "signed_replay": "allowed",
        "approved_draft": "allowed",
    }
    assert "mock://" not in json.dumps(report)
