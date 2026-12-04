"""sahasrahbot.py turns on faulthandler, so a native crash leaves a stack in the journal.

Production died with SIGSEGV on 2026-12-03 and left nothing behind: no Python
traceback, no Sentry event. faulthandler prints every thread's stack to stderr
before the process dies.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_RUNNER = """
import sys
sys.path.insert(0, {root!r})
sys.path.insert(0, {tests!r})
import conftest  # installs config.example.py as `config`
import faulthandler
assert not faulthandler.is_enabled()
import sahasrahbot
print(faulthandler.is_enabled())
"""


def test_entry_point_enables_faulthandler():
    code = _RUNNER.format(root=str(ROOT), tests=str(ROOT / "tests"))
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, timeout=120)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "True"
