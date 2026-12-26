"""Run two groups of subprocess-heavy test modules beside normal PR discovery."""
from contextlib import ExitStack, contextmanager, suppress
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

HOME = ("test_disable_verify", "test_home_guard", "test_override_notice", "test_setupwraith_home_guard")
RECOVERY = (
    "test_adb_exposure", "test_check_fix_record", "test_empty_list",
    "test_recovery_address_change", "test_recovery_home_chooser", "test_recovery_home_not_a_launcher",
    "test_recovery_old_chooser_record", "test_recovery_record", "test_recovery_record_lan_address",
    "test_restore_command_line", "test_restore_stock_launcher", "test_restore_venv_hint",
)
GROUPS = {name: group for group, modules in (("home", HOME), ("recovery", RECOVERY)) for name in modules}


def test_ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


class Discovery(unittest.TestLoader):
    """Discover everything in the checkout, including new tests and custom suites."""
    def __init__(self):
        super().__init__()
        self.groups = {"home": {}, "recovery": {}}

    def loadTestsFromModule(self, module, *args, **kwargs):
        suite = super().loadTestsFromModule(module, *args, **kwargs)
        group = GROUPS.get(module.__name__)
        if not group or hasattr(module, "load_tests"):
            return suite
        self.groups[group][module.__name__] = list(test_ids(suite))
        return self.suiteClass()


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []

    def startTest(self, test):
        super().startTest(test)
        self.started.append(test.id())


def run(suite, expected):
    if not expected or list(test_ids(suite)) != expected:
        raise RuntimeError("Discovery changed in the isolated checkout")
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    if not result.wasSuccessful():
        return False
    # A skipped fixture prevents its tests from starting at all.
    fixtures = tuple(m[1] + "." for test, _ in result.skipped
                     if (m := re.fullmatch(r"setUp(?:Module|Class) \((.+)\)", test.id())))
    if result.started != [t for t in expected if not t.startswith(fixtures)]:
        raise RuntimeError("Test execution differs from discovery")
    return True


def selected(manifest):
    modules = json.loads(manifest.read_bytes())
    loader = unittest.TestLoader()
    suite = unittest.TestSuite(loader.discover("tests", name + ".py") for name in modules)
    if not run(suite, [case for ids in modules.values() for case in ids]):
        return False
    manifest.write_text("passed", encoding="ascii")
    return True


@contextmanager
def isolated(label, modules):
    with tempfile.TemporaryDirectory() as folder:
        temporary = Path(folder).resolve()
        if temporary.is_relative_to(Path.cwd()):
            raise RuntimeError("Temporary files must be outside the checkout")
        checkout = temporary / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "checkout-index", "--all", "--prefix=" + checkout.as_posix() + "/"],
                       check=True, timeout=60)
        manifest = temporary / "modules.json"
        manifest.write_text(json.dumps(modules), encoding="utf-8")
        env = dict(os.environ)
        for key in ("HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME"):
            path = temporary / key
            path.mkdir()
            env[key] = str(path)
        env["TEMP"] = env["TMP"] = env["TMPDIR"]
        command = [sys.executable, Path(__file__).resolve(), manifest]
        with (temporary / "log").open("w+b") as log:
            child = subprocess.Popen(command, cwd=checkout, env=env, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
            try:
                yield child, manifest
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                log.seek(0)
                print(f"::group::{label}", flush=True)
                shutil.copyfileobj(log, sys.stdout.buffer)
                print("\n::endgroup::", flush=True)


def main():
    loader = Discovery()
    rest = loader.discover("tests")
    names = list(test_ids(rest))
    moved = [t for group in loader.groups.values() for tests in group.values() for t in tests]
    all_ids = names + moved
    if loader.errors or not all(isinstance(t, str) and t for t in all_ids) or len(set(all_ids)) != len(all_ids):
        raise RuntimeError("\n".join(loader.errors) or "Invalid or duplicate test IDs")
    with ExitStack() as stack:
        jobs = [stack.enter_context(isolated(label, group))
                for label, group in loader.groups.items() if group]
        ok = run(rest, names)
        for child, manifest in jobs:
            if child.wait(timeout=240) or manifest.read_bytes() != b"passed":
                ok = False
        return ok


if __name__ == "__main__":
    sys.path[0] = str(Path.cwd())
    if not shutil.which("pwsh") or importlib.util.find_spec("adb_shell") is None:
        sys.exit("Run with PowerShell on PATH and the tools virtual environment")
    if len(sys.argv) > 1:
        sys.exit(0 if selected(Path(sys.argv[1])) else 1)
    if not main():
        sys.exit(1)
    print("All test groups completed", flush=True)
