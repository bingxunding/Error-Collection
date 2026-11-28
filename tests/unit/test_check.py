"""Unit tests for "run_experiment.py check", on constructed experiments.

Run from the Error Collection directory (macOS or Linux):

    python3 -m unittest discover -s tests/unit -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import helpers
from helpers import LAUNCHER, TIMEOUT

EXPERIMENT_ID = "experiment_007"


class CheckTestCase(unittest.TestCase):
    """A healthy experiment: experiment.json, one CMake cache and one complete record."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rlc-monitor-check-")
        self.conda = os.path.join(self.root, "conda")
        os.makedirs(os.path.join(self.conda, "bin"))
        self.compiler = os.path.join(self.conda, "bin", "rlc")
        helpers.write_script(self.compiler, "#!/bin/sh\nexit 0\n")
        self.logs = os.path.join(self.root, "logs")
        self.workspaces = os.path.join(self.root, "workspaces")
        self.experiment_dir = os.path.join(self.logs, EXPERIMENT_ID)
        self.workspace = os.path.join(self.workspaces, EXPERIMENT_ID)
        os.makedirs(self.experiment_dir)
        os.makedirs(self.workspace)
        self.primary_log = os.path.join(self.logs, "monitor_errors.log")
        self.fallback_log = os.path.join(self.root, "fallback_errors.log")
        # Entries written before the experiment started are not "new".
        old_entry = self.error_entry()
        for path in (self.primary_log, self.fallback_log):
            self.append_entry(path, old_entry)
        self.write_experiment_json()
        self.build = os.path.join(self.workspace, "build_cmake")
        self.write_cache(self.build)
        self.counter = 0
        self.add_record("success", arguments=[
            os.path.join(self.workspace, "game_main.rl"), "--clang=/x/clang", "-g", "-o",
            os.path.join(self.build, "result", "game")])

    def tearDown(self):
        helpers.remove_tree(self.root)

    # -- construction helpers ------------------------------------------------

    def error_entry(self, experiment_id=EXPERIMENT_ID, project_root=None):
        return {"timestamp": "2026-11-27T10:00:00.000000Z", "experiment_id": experiment_id,
                "invocation_id": None, "project_root": project_root or self.workspace,
                "message": "constructed entry"}

    def append_entry(self, path, entry):
        with open(path, "a", encoding="ascii") as handle:
            handle.write(json.dumps(entry) + "\n")

    def write_experiment_json(self, **overrides):
        document = {
            "experiment_id": EXPERIMENT_ID,
            "game": "kuhn_poker",
            "agent": "codex",
            "compiler": {"path": self.compiler, "realpath": os.path.realpath(self.compiler)},
            "workspace": self.workspace,
            "log_dir": self.logs,
            "error_logs": {
                "primary": {"path": self.primary_log,
                            "size_at_start": os.path.getsize(self.primary_log)},
                "fallback": {"path": self.fallback_log,
                             "size_at_start": os.path.getsize(self.fallback_log)},
            },
        }
        document.update(overrides)
        helpers.write_json(os.path.join(self.experiment_dir, "experiment.json"), document)

    def write_cache(self, build, enabled="ON", log_dir=None, rlc=None):
        os.makedirs(build, exist_ok=True)
        lines = ["# This is the CMakeCache file.", "",
                 "//Path to a program.", "RLC:FILEPATH=%s" % (rlc or self.compiler)]
        if enabled is not None:
            lines.append("RLC_MONITOR_ENABLED:BOOL=%s" % enabled)
        lines.append("RLC_MONITOR_LOG_DIR:PATH=%s" % (log_dir or self.logs))
        lines.append("RLC_MONITOR_WRAPPER:FILEPATH=/somewhere/rlc_wrapper.py")
        with open(os.path.join(build, "CMakeCache.txt"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    def add_record(self, status, logging_complete=True, directory=None, project_root=None,
                   arguments=None, parent=None, issue=None):
        self.counter += 1
        name = "invocation_20261127T1000%02d000000Z_%08x" % (self.counter, self.counter)
        path = os.path.join(directory or self.experiment_dir, name)
        os.makedirs(path)
        metadata = {
            "invocation_id": name, "experiment_id": EXPERIMENT_ID, "experiment_id_issue": issue,
            "status": status, "logging_complete": logging_complete,
            "logging_errors": [] if logging_complete else ["cannot save stdout.txt: injected"],
            "project_root": project_root or self.workspace,
            "arguments": arguments or [], "parent_cmdline": parent,
            "exit_code": {"success": 0, "failed": 1}.get(status),
        }
        if status == "signaled":
            metadata["signal"] = "SIGTERM"
        helpers.write_json(os.path.join(path, "metadata.json"), metadata)
        return path

    def run_check(self, conda=True):
        environment = dict(os.environ)
        environment.pop("CONDA_PREFIX", None)
        if conda:
            environment["CONDA_PREFIX"] = self.conda
        return subprocess.run(
            [sys.executable, LAUNCHER, "check", EXPERIMENT_ID, "--log-dir", self.logs,
             "--workspace-root", self.workspaces],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT)

    def assertPass(self, result):
        report = result.stdout.decode()
        self.assertEqual(result.returncode, 0, report + result.stderr.decode())
        self.assertIn("RLC monitor check for %s: PASS" % EXPERIMENT_ID, report)
        return report

    def assertFail(self, result, fragment):
        report = result.stdout.decode()
        self.assertEqual(result.returncode, 1, report + result.stderr.decode())
        self.assertIn("RLC monitor check for %s: FAIL" % EXPERIMENT_ID, report)
        self.assertIn(fragment, report)
        return report


class PassingCheckTests(CheckTestCase):

    def test_healthy_experiment_passes(self):
        self.add_record("success", arguments=["game_test.rl", "--python", "-o", "/t/wrapper.py"],
                        parent=["/conda/bin/python3.11", "/conda/bin/rlc-test", "game_test.rl"])
        self.add_record("success", arguments=["game.rl", "--shared", "--pylib", "-o", "/t/lib.so"],
                        parent=["/conda/bin/python3.11", "/conda/bin/rlc-action", "game.rl"])
        self.add_record("success", arguments=["game_fuzz.rl", "-i", self.workspace, "-g",
                                              "--fuzzer", "--compile", "--ir"])
        report = self.assertPass(self.run_check())
        self.assertIn("invocations:   4", report)
        self.assertIn("by status:     success 4", report)
        self.assertIn("game_build 1", report)
        self.assertIn("fuzzer_ir 1", report)
        self.assertIn("rlc_test 1", report)
        self.assertIn("rlc_action 1", report)

    def test_failed_and_signaled_records_pass(self):
        self.add_record("failed")
        self.add_record("signaled")
        report = self.assertPass(self.run_check())
        self.assertIn("failed 1", report)
        self.assertIn("signaled 1", report)

    def test_unrelated_new_error_log_entries_pass(self):
        elsewhere = os.path.join(self.root, "other workspace")
        self.append_entry(self.primary_log, self.error_entry("experiment_008", elsewhere))
        self.append_entry(self.fallback_log, self.error_entry(None, elsewhere))
        self.assertPass(self.run_check())

    def test_unassigned_records_from_elsewhere_pass(self):
        unassigned = os.path.join(self.logs, "unassigned")
        self.add_record("success", directory=unassigned, issue="missing",
                        project_root=os.path.join(self.root, "other workspace"))
        self.assertPass(self.run_check())


class FailingCheckTests(CheckTestCase):

    def test_missing_experiment_json(self):
        os.unlink(os.path.join(self.experiment_dir, "experiment.json"))
        self.assertFail(self.run_check(), "experiment.json is missing")

    def test_unparseable_experiment_json(self):
        helpers.write_bytes(os.path.join(self.experiment_dir, "experiment.json"), b"{not json")
        self.assertFail(self.run_check(), "experiment.json is missing")

    def test_no_cmake_cache(self):
        os.unlink(os.path.join(self.build, "CMakeCache.txt"))
        self.assertFail(self.run_check(), "no CMakeCache.txt found")

    def test_monitor_not_enabled_in_a_cache(self):
        for enabled in ("OFF", None):
            with self.subTest(enabled=enabled):
                self.write_cache(self.build, enabled=enabled)
                self.assertFail(self.run_check(), "the RLC monitor is not enabled")

    def test_any_cache_with_the_monitor_disabled_fails(self):
        self.write_cache(os.path.join(self.workspace, "build_other"), enabled="OFF")
        self.assertFail(self.run_check(), "build_other/CMakeCache.txt: the RLC monitor is not enabled")

    def test_log_dir_mismatch(self):
        self.write_cache(self.build, log_dir=os.path.join(self.root, "other logs"))
        self.assertFail(self.run_check(), "RLC_MONITOR_LOG_DIR is")

    def test_compiler_mismatch(self):
        other = os.path.join(self.root, "other-rlc")
        helpers.write_script(other, "#!/bin/sh\nexit 0\n")
        self.write_cache(self.build, rlc=other)
        self.assertFail(self.run_check(), "but the experiment's real compiler is")

    def test_no_invocation_records(self):
        for path in helpers.invocation_dirs(self.experiment_dir):
            helpers.remove_tree(path)
        self.assertFail(self.run_check(), "the experiment has no invocation records")

    def test_running_record(self):
        self.add_record("running", logging_complete=False)
        self.assertFail(self.run_check(), "status is running")

    def test_wrapper_error_record(self):
        self.add_record("wrapper_error", logging_complete=False)
        self.assertFail(self.run_check(), "status is wrapper_error")

    def test_incomplete_logging(self):
        self.add_record("success", logging_complete=False)
        self.assertFail(self.run_check(), "logging is incomplete")

    def test_record_without_metadata(self):
        os.makedirs(os.path.join(self.experiment_dir, "invocation_20261127T110000000000Z_deadbeef"))
        self.assertFail(self.run_check(), "metadata.json is missing or unreadable")

    def test_unassigned_record_from_this_workspace(self):
        unassigned = os.path.join(self.logs, "unassigned")
        self.add_record("success", directory=unassigned, issue="missing")
        self.assertFail(self.run_check(), "was not assigned to the experiment")

    def test_new_primary_error_log_entry(self):
        self.append_entry(self.primary_log, self.error_entry(EXPERIMENT_ID, "/unrelated/root"))
        self.assertFail(self.run_check(), "the primary error log")

    def test_new_fallback_error_log_entry(self):
        self.append_entry(self.fallback_log,
                          self.error_entry(None, os.path.join(self.workspace, "sub")))
        self.assertFail(self.run_check(), "the fallback error log")

    def test_truncated_error_log_is_read_from_the_start(self):
        # The log is now smaller than the recorded start offset: it was replaced.
        self.write_experiment_json(error_logs={
            "primary": {"path": self.primary_log, "size_at_start": 10 ** 6},
            "fallback": {"path": self.fallback_log, "size_at_start": 0},
        })
        report = self.assertFail(self.run_check(), "the primary error log")
        self.assertIn("it was read from the beginning", report)

    def test_conda_environment_is_required(self):
        result = self.run_check(conda=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"CONDA_PREFIX", result.stderr)


if __name__ == "__main__":
    unittest.main()
