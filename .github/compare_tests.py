"""Exercise the PR helper on the exact fork revision and check every outcome."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tempfile
import time


ROOT = Path.cwd()
SCRIPT = ROOT / ".github" / "run_pr_tests.py"
SERIAL = ["tools/venv/bin/python", "-m", "unittest", "discover", "-s", "tests", "-v"]
SPLIT = ["tools/venv/bin/python", ".github/run_pr_tests.py"]
IDENTIFIER = re.compile(r"^test\w+ \((test[\w.]+)\)", re.M)


def require(value, label):
    if not value:
        raise RuntimeError(label)


def record(label, **data):
    print(label, json.dumps(data, sort_keys=True), flush=True)


def parse(log):
    found = list(IDENTIFIER.finditer(log))
    keys = []
    skipped = {}
    for j, match in enumerate(found):
        block = log[match.start():found[j+1].start() if j + 1 < len(found) else len(log)]
        name = match[1]
        keys.append(name)
        status = re.search(r"(?:\.\.\. |^)skipped (.+)$", block, re.M)
        if status:
            skipped[name] = status[1]
    runs = [(int(n), float(seconds)) for n, seconds in re.findall(r"^Ran (\d+) tests in ([.0-9]+)s", log, re.M)]
    skips = sum(int(n) for n in re.findall(r"^OK \(skipped=(\d+)\)", log, re.M))
    require(len(keys) == len(set(keys)) == sum(n for n, _ in runs) == 2340, f"Case mismatch {len(keys)}, {runs}")
    require(len(skipped) == skips == 33, f"Skip mismatch {len(skipped)}, {skips}")
    require(any(t.startswith("test_tv_reboot.RebootTest.") for t in keys), "Reboot ran outside the venv")
    require(not any(".RebootInToolsVenvTest." in t for t in keys), "Reboot delegated")
    return keys, skipped, runs


def clean():
    for flag in ([], ["--cached"]):
        sp.run(["git", "diff", *flag, "--exit-code", "--stat"], check=True, timeout=20)


def timed(workers, index, env, marker):
    clean()
    if marker:
        marker.write_text("")
    start = time.monotonic()
    child = sp.run(SERIAL if workers == 1 else SPLIT, env=env, stdout=sp.PIPE, stderr=sp.STDOUT, timeout=440)
    elapsed = time.monotonic() - start
    log = child.stdout.decode("utf-8", "replace")
    if child.returncode:
        print(log[-3000:], flush=True)
        raise RuntimeError("Test failure")
    clean()
    keys, skips, runs = parse(log)
    payload = [sorted(keys), skips]
    require(len(runs) == workers, "Unexpected group count")
    if workers == 3:
        require(log.rstrip().endswith("All test groups completed"), "Incomplete execution")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    calls = None if marker is None else sorted(marker.read_text().splitlines())
    record("TRIAL", index=index, workers=workers, seconds=round(elapsed, 4), cases=len(keys), skipped=len(skips),
           ps=len(calls) if calls is not None else None, runs=runs, digest=digest)
    return keys, skips, runs, calls, elapsed


def compare(index, instrument=False):
    with tempfile.TemporaryDirectory() as home:
        env = os.environ.copy()
        marker = None
        if instrument:
            real = shutil.which("pwsh")
            marker = Path(home) / "commands"
            wrapper = Path(home) / "pwsh"
            wrapper.write_text("#!/bin/bash\n" + 'case "$3" in */disable.ps1) echo disable.ps1;; */restore.ps1) echo restore.ps1;; *) echo other;; esac >> "$COMMAND_LOG"\nexec "$REAL_PS" "$@"\n')
            wrapper.chmod(0o755)
            env.update(REAL_PS=real, COMMAND_LOG=str(marker), PATH=home + os.pathsep + env["PATH"])
        measured = {}
        for worker in ([1, 3] if index % 2 == 1 else [3, 1]):
            measured[worker] = timed(worker, index, env, marker)
        a, b = measured[1], measured[3]
        require(set(a[0]) == set(b[0]) and a[1] == b[1], "Discovery or skip mismatch")
        offset = 0
        for count, seconds in b[2]:
            group = b[0][offset:offset + count]
            members = set(group)
            require(group == [case for case in a[0] if case in members], "Order changed")
            offset += count
        if instrument:
            require(a[3] == b[3] and "disable.ps1" in a[3], "PowerShell call mismatch")
        require(b[-1] < a[-1], "Speedup did not hold")
        record("PAIR", index=index, factor=round(a[-1] / b[-1], 5), inventory=True, order=True,
               skips=True, ps_verified=instrument)


def controls():
    outcomes = []
    with tempfile.TemporaryDirectory() as folder:
        repo = Path(folder)
        tests = repo / "tests"
        tests.mkdir()
        sp.run(["git", "init", "-q"], cwd=repo, check=True)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        def update(module, program):
            target = tests / (module + ".py")
            target.write_text("import os, sys, time, subprocess, unittest\n" + program)
            sp.run(["git", "add", "--", target.relative_to(repo)], check=True, cwd=repo)
        def simple(module, body):
            update(module, "class Example(unittest.TestCase):\n    def test_one(self):\n        " + body + "\n")
        def check(name, good, need="", use=SCRIPT):
            child = sp.run([sys.executable, str(use)], cwd=repo, env=env, stdout=sp.PIPE,
                           stderr=sp.STDOUT, timeout=30, text=True)
            ok = child.returncode == 0 and child.stdout.rstrip().endswith("All test groups completed")
            if ok != good or need not in child.stdout:
                print(child.stdout[-1800:], flush=True)
                raise RuntimeError("Failed negative control " + name)
            outcomes.append([name, ok])
        names = ["test_disable_verify", "test_recovery_record", "test_unknown"]
        for name in names:
            simple(name, "print('seen-' + __name__)")
        for name in names:
            check("success_" + name, True, "seen-" + name)
        for name in names:
            simple(name, "self.fail('expected failure')")
            check("failure_" + name, False, "expected failure")
            simple(name, "pass")
        update(names[0], "class Special(unittest.TestSuite):\n    def run(self, result, debug=False):\n        print('custom-suite')\n        return super().run(result, debug)\n"
               "class Case(unittest.TestCase):\n    def test_foo(self): pass\n"
               "def load_tests(loader, tests, pattern): return Special(tests)\n")
        check("custom-suite", True, "custom-suite")
        update(names[0], "class Special(unittest.TestCase):\n    @unittest.expectedFailure\n    def test_example(self): self.fail('intentional')\n")
        check("expected-failure", True, "expected failure")
        update(names[0], "class Special(unittest.TestCase):\n    @unittest.expectedFailure\n    def test_example(self): pass\n")
        check("unexpected-success", False, "unexpected success")
        simple(names[0], "with self.subTest(number=1): self.skipTest('only a subtest')")
        check("subtest-skip", True, "only a subtest")
        update(names[0], "class Special(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('class fixture')\n    def test_example(self): self.fail()\n")
        check("class-skip", True, "class fixture")
        update(names[0], "def setUpModule(): raise unittest.SkipTest('module fixture')\nclass Special(unittest.TestCase):\n    def test_example(self): self.fail()\n")
        check("module-skip", True, "module fixture")
        update(names[0], "class Special(unittest.TestCase):\n    def id(self): return ''\n    def test_example(self): self.fail()\n")
        check("empty-id", False, "Invalid or duplicate")
        update(names[0], "class Special(unittest.TestCase):\n    def id(self): return 'a'\n    def test_1(self): pass\n    def test_2(self): pass\n")
        check("duplicate-id", False, "Invalid or duplicate")
        update(names[0], "raise ImportError('check discovery')\n")
        check("import-error", False, "check discovery")
        simple(names[0], "os._exit(37)")
        check("worker-crash", False)
        simple(names[0], "os._exit(0)")
        check("silent-exit", False)
        simple(names[0], "pass")
        update(names[1], "class SkipAll(unittest.TestCase):\n    def run(self, result=None): return result\n    def test_lost(self): self.fail()\n")
        check("missing-run", False, "Test execution differs")
        if os.name == "posix":
            marker = repo / "descendant-alive"
            env["DESCENDANT_MARKER"] = str(marker)
            simple(names[1], "subprocess.Popen([sys.executable, '-c', \"import os, time; time.sleep(2.2); open(os.environ['DESCENDANT_MARKER'], 'wb').close()\"]); print('waiting', flush=True); time.sleep(15)")
            quick = repo / "short_limit.py"
            quick.write_text(SCRIPT.read_text().replace("child.wait(timeout=240)", "child.wait(timeout=1)"))
            check("timeout", False, "waiting", quick)
            time.sleep(2.5)
            require(not marker.exists(), "A subprocess survived the timeout")
            outcomes.append(["descendant-stopped", True])
    record("CONTROLS", results=outcomes)


if __name__ == "__main__":
    require(sys.version_info[:2] == (3, 12), "Python version")
    require(not os.environ.get("CLEANYOURTV_STRICT"), "Unexpected strict setting")
    plan = int(sys.argv[1])
    record("RUNNER", version=sys.version.split()[0], cpus=os.cpu_count(), plan=plan)
    if plan == 1:
        controls()
    for index in {1: [1, 2], 2: [3, 4], 3: [5]}[plan]:
        compare(index, index == 5)
