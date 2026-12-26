"""Check the shell step against isolated test fixtures before using it in CI."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile

COMMAND = r"""tools/venv/bin/python .github/run_pr_tests.py 2>&1 | tee "$RUNNER_TEMP/test-output"
[[ "$(tail -n 1 "$RUNNER_TEMP/test-output")" == "All test groups completed" ]]"""
root = Path.cwd()
answers = []
for label, primary, group, body, expected in [
    ("normal", "pass", "test_disable_verify", "pass", 0),
    ("home", "pass", "test_disable_verify", "self.fail('group failure')", 1),
    ("recovery", "pass", "test_recovery_record", "self.fail('group failure')", 1),
    ("foreground", "self.fail('primary failure')", "", "", 1),
    ("worker_quit", "pass", "test_disable_verify", "os._exit(0)", 1),
    ("foreground_quit", "os._exit(0)", "", "", 1),
    ("late_failure", "print('All test groups completed', flush=True); os._exit(37)", "", "", 37),
]:
    with tempfile.TemporaryDirectory() as fixture:
        directory = Path(fixture)
        checkout = directory / "checkout"
        tests = checkout / "tests"
        tests.mkdir(parents=True)
        (checkout / "tools").symlink_to(root / "tools", target_is_directory=True)
        (checkout / ".github").mkdir()
        shutil.copyfile(root / ".github/run_pr_tests.py", checkout / ".github/run_pr_tests.py")
        for module, action in [("test_future", primary), (group, body)]:
            if module:
                content = "import unittest, os\nclass Case(unittest.TestCase):\n    def test_one(self):\n        "
                (tests / (module + ".py")).write_text(content + action + "\n")
        subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
        subprocess.run(["git", "add", "--", "tests"], cwd=checkout, check=True)
        trial = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", COMMAND],
            cwd=checkout, env=dict(os.environ, RUNNER_TEMP=str(directory)), text=True,
            capture_output=True, timeout=40,
        )
        if (trial.returncode != expected or
                (group and expected == 1 and body.startswith("self") and "group failure" not in trial.stdout) or
                (expected == 0 and trial.stdout.count("Ran 1 test in") != 2)):
            raise RuntimeError((label, trial.returncode, trial.stdout, trial.stderr))
        answers.append(dict(case=label, expected=expected, observed=trial.returncode))
print("SHELL", json.dumps(answers))
