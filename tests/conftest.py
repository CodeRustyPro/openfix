"""Run the isolation tests when the local doctor has provisioned the guest."""

import os
from pathlib import Path

archive = Path(__file__).resolve().parents[1] / ".openfix" / "python.zip"
if archive.is_file():
    os.environ.setdefault("OPENFIX_RUNTIME", str(archive))
