"""Compare isolated module groups with an unchanged Linux test inventory."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path.cwd()
SCRIPT = Path(__file__).resolve()
HOME = ("test_disable_verify", "test_home_guard", "test_override_notice", "test_setupwraith_home_guard")
RECOVERY = (
    "test_adb_exposure", "test_check_fix_record", "test_empty_list",
    "test_recovery_address_change", "test_recovery_home_chooser", "test_recovery_home_not_a_launcher",
    "test_recovery_old_chooser_record", "test_recovery_record", "test_recovery_record_lan_address",
    "test_restore_command_line", "test_restore_stock_launcher", "test_restore_venv_hint",
)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def read_tests(group):
    sys.path.insert(0, str(ROOT))
    loader = unittest.TestLoader()
    if group:
        sys.path.insert(0, str(ROOT / "tests"))
        suite = loader.loadTestsFromNames(group)
    else:
        suite = loader.discover("tests")
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    tests = list(cases(suite))
    names = [case.id() for case in tests]
    require(names and len(names) == len(set(names)), "Missing or duplicate cases")
    return suite, tests, names


def group_for(key, count):
    module = key.rsplit(".", 1)[-1] if key.startswith("unittest.loader.ModuleSkipped.") else key.split(".")[0]
    if count > 1 and module in HOME:
        return "home"
    if count > 2 and module in RECOVERY:
        return "recovery"
    return "other"


class RecordedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.visited = []

    def startTest(self, test):
        super().startTest(test)
        self.visited.append(test.id())


def run_worker(role, count, path):
    group = {"home": HOME, "recovery": RECOVERY, "other": ()}[role]
    suite, tests, names = read_tests(group)
    chosen = [case for case in tests if group_for(case.id(), count) == role]
    require(chosen and (not group or chosen == tests), "Empty or incorrect group")
    selected = [case.id() for case in chosen]
    if count > 1:
        suite = unittest.TestSuite(chosen)
    result = unittest.TextTestRunner(verbosity=2, resultclass=RecordedResult).run(suite)
    require(result.wasSuccessful(), "Tests failed")
    require(result.testsRun == len(selected) and result.visited == selected, "Run count mismatch")
    require(not result.expectedFailures and not result.unexpectedSuccesses, "Review expected failures")
    skipped = {case.id(): reason for case, reason in result.skipped}
    require(len(skipped) == len(result.skipped) and skipped.keys() <= set(selected), "Untracked skip")
    data = {"found": names, "run": selected, "skipped": skipped, "shell": shutil.which("pwsh"),
            "executable": sys.executable, "site": importlib.util.find_spec("adb_shell") is not None}
    path.write_text(json.dumps(data))


def verify(results, count):
    require(set(results) == set(("other", "home", "recovery")[:count]), "Missing worker")
    inventory = results["other"]["found"]
    require(inventory and len(set(inventory)) == len(inventory), "Bad discovery")
    skips = {}
    for role, doc in results.items():
        expected = [t for t in inventory if group_for(t, count) == role]
        require(doc["run"] == expected and expected, "Changed order or membership of " + role)
        require(doc["skipped"].keys() <= set(expected), "Skip assigned to wrong group")
        require(doc["executable"] == sys.executable and doc["shell"] == shutil.which("pwsh"), "Changed runtime")
        require(doc["site"] == (importlib.util.find_spec("adb_shell") is not None), "Dependency visibility")
        skips.update(doc["skipped"])
    return inventory, skips


def trial(count, timeout=440):
    start = time.monotonic()
    results = {}
    children = {}
    with tempfile.TemporaryDirectory() as base:
        directory = Path(base).resolve()
        require(not directory.is_relative_to(ROOT), "Place temporary files outside the source tree")
        try:
            for role in ("other", "home", "recovery")[:count]:
                work = directory / role
                work.mkdir()
                root = ROOT
                if role != "other":
                    root = work / "repo"
                    root.mkdir()
                    subprocess.run(["git", "checkout-index", "--all", "--prefix=" + root.as_posix() + "/"],
                                   check=True, cwd=ROOT, timeout=60)
                env = os.environ.copy()
                for name in ["HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "TMP", "TEMP"]:
                    key = "tmp" if name in ("TMPDIR", "TMP", "TEMP") else name
                    destination = work / key
                    destination.mkdir(exist_ok=True)
                    env[name] = str(destination)
                with (work / "output.log").open("wb") as stream:
                    children[role] = subprocess.Popen(
                        [sys.executable, SCRIPT, role, str(count), work / "cases.json"],
                        cwd=root, stdout=stream, stderr=subprocess.STDOUT, env=env)
            for child in children.values():
                child.wait(timeout=max(1, timeout - (time.monotonic() - start)))
        finally:
            for role, child in children.items():
                if child.poll() is None:
                    child.kill()
                    child.wait()
                log = (directory / role / "output.log").read_text(errors="replace")
                if child.returncode:
                    print(role, "exit", child.returncode, log, flush=True)
                else:
                    print(role, "OK", log[-105:], flush=True)
        for role, child in children.items():
            require(not child.returncode, "Worker failure in " + role)
            results[role] = json.loads((directory / role / "cases.json").read_bytes())
        canonical = verify(results, count)
        lengths = [len(data["run"]) for data in results.values()]
    elapsed = time.monotonic() - start
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    print("MEASURE", json.dumps({"workers": count, "seconds": round(elapsed, 4), "cases": len(canonical[0]),
                                 "skips": len(canonical[1]), "split": lengths, "digest": digest}), flush=True)
    return canonical, elapsed


def check_tree():
    subprocess.run(["git", "diff", "--exit-code", "--stat"], check=True, timeout=20)
    subprocess.run(["git", "diff", "--cached", "--exit-code", "--stat"], check=True, timeout=20)


def compare():
    require(not os.environ.get("CLEANYOURTV_STRICT"), "Use pull request settings")
    require(shutil.which("pwsh") and importlib.util.find_spec("adb_shell"), "Missing prerequisites")
    print("RUNNER", os.cpu_count(), shutil.which("pwsh"), sys.version.split()[0], flush=True)
    check_tree()
    control, reference = trial(1)
    require((len(control[0]), len(control[1])) == (2340, 33), "Unexpected serial inventory")
    for i, workers in enumerate([2, 3, 3, 1, 1, 3, 3, 1, 1, 3]):
        candidate, elapsed = trial(workers)
        require(candidate == control, "Membership, order or skip mismatch")
        check_tree()
        if i == 0:
            require(elapsed < reference * 1.07, "Two-worker run regressed")
        if i == 1:
            require(elapsed < reference * 0.85, "Insufficient speedup for further trials")


if __name__ == "__main__":
    if len(sys.argv) == 4:
        run_worker(sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]))
    else:
        compare()
