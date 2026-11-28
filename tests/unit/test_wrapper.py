"""Unit tests for rlc_monitor/rlc_wrapper.py, using a fake compiler.

Run from the Error Collection directory (macOS or Linux):

    python3 -m unittest discover -s tests/unit -v

The wrapper may append entries to the fixed fallback error log
/tmp/rlc_monitor_errors_<uid>.log. The tests recognise their own entries by
project_root, and remove them at the end if nothing else was appended meanwhile.
"""

import hashlib
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import unittest

import helpers
from helpers import FAULT_DRIVER, TIMEOUT, WRAPPER

SESSION_ROOT = None
FALLBACK = None

GAME_SOURCES = {
    "game.rl": b"fun answer() -> Int:\n    return 42\n",
    "game_main.rl": b"import game\n\nfun main() -> Int:\n    return answer() - 42\n",
    "game_test.rl": b"import game\n\nfun test_answer() -> Bool:\n    return answer() == 42\n",
    "game_fuzz.rl": b"import game\n\nfun fuzz(Vector<Byte> input):\n    return\n",
}


def setUpModule():
    global SESSION_ROOT, FALLBACK
    FALLBACK = helpers.FallbackLog()
    SESSION_ROOT = tempfile.mkdtemp(prefix="rlc-monitor-unit-")


def tearDownModule():
    FALLBACK.restore(SESSION_ROOT)
    helpers.remove_tree(SESSION_ROOT)


def wait_for_file(path, timeout=30):
    deadline = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for %s" % path)
        time.sleep(0.02)


def expected_snapshot_id(project):
    names = sorted(name for name in os.listdir(project)
                   if name.endswith(".rl") and os.path.isfile(os.path.join(project, name)))
    digest = hashlib.sha256()
    for name in names:
        digest.update(name.encode() + b"\0" + helpers.read_bytes(os.path.join(project, name)) + b"\0")
    return digest.hexdigest()


class WrapperTestCase(unittest.TestCase):
    """A project with four .rl files, a fake compiler and an initialised experiment."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="case-", dir=SESSION_ROOT)
        self.bin_dir = os.path.join(self.root, "bin")
        os.mkdir(self.bin_dir)
        self.fake = helpers.make_fake_compiler(self.bin_dir)
        self.project = os.path.join(self.root, "game project")
        os.mkdir(self.project)
        for name, data in GAME_SOURCES.items():
            helpers.write_bytes(os.path.join(self.project, name), data)
        # Files below the project root are not part of the (non-recursive) snapshot.
        os.mkdir(os.path.join(self.project, "traces"))
        helpers.write_bytes(os.path.join(self.project, "traces", "nested.rl"), b"# nested\n")
        self.logs = os.path.join(self.root, "logs")
        os.mkdir(self.logs)
        self.experiment_id = "experiment_%d" % random.randint(100000, 999999)
        self.experiment_dir = os.path.join(self.logs, self.experiment_id)
        os.mkdir(self.experiment_dir)
        helpers.write_json(os.path.join(self.experiment_dir, "experiment.json"),
                           {"experiment_id": self.experiment_id})

    def tearDown(self):
        helpers.remove_tree(self.root)

    # -- running ----------------------------------------------------------

    def environment(self, **variables):
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(("FAKE_RLC_", "RLC_MONITOR_"))}
        environment["EXPERIMENT_ID"] = self.experiment_id
        for key, value in variables.items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
        return environment

    def output_files(self, stdout_data, stderr_data):
        stdout_file = os.path.join(self.root, "stdout-%d.bin" % random.getrandbits(32))
        stderr_file = os.path.join(self.root, "stderr-%d.bin" % random.getrandbits(32))
        helpers.write_bytes(stdout_file, stdout_data)
        helpers.write_bytes(stderr_file, stderr_data)
        return {"FAKE_RLC_STDOUT_FILE": stdout_file, "FAKE_RLC_STDERR_FILE": stderr_file}

    def default_options(self):
        return ["--real-rlc", self.fake, "--log-dir", self.logs, "--project-root", self.project]

    def wrapper_command(self, arguments, options=None, failing_file=None):
        if failing_file is None:
            command = [sys.executable, WRAPPER]
        else:
            command = [sys.executable, FAULT_DRIVER, failing_file]
        if options is None:
            options = self.default_options()
        return command + options + ["--"] + list(arguments)

    def run_direct(self, arguments, environment, stdin=b"", cwd=None, **kwargs):
        return subprocess.run(
            [self.fake] + list(arguments), input=stdin, env=environment,
            cwd=cwd or self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=TIMEOUT, **kwargs)

    def run_wrapped(self, arguments, environment, stdin=b"", cwd=None, options=None,
                    failing_file=None, **kwargs):
        return subprocess.run(
            self.wrapper_command(arguments, options, failing_file), input=stdin,
            env=environment, cwd=cwd or self.project, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=TIMEOUT, **kwargs)

    def start_wrapped(self, arguments, environment, **kwargs):
        return subprocess.Popen(
            self.wrapper_command(arguments), env=environment, cwd=self.project,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)

    # -- assertions -------------------------------------------------------

    def assertSameResult(self, direct, wrapped):
        self.assertEqual(wrapped.returncode, direct.returncode)
        self.assertEqual(wrapped.stdout, direct.stdout)
        self.assertEqual(wrapped.stderr, direct.stderr)

    def new_record(self, directory, before):
        """Return (path, metadata) of the single invocation record not in before."""
        new = [path for path in helpers.invocation_dirs(directory) if path not in before]
        self.assertEqual(len(new), 1, "expected one new record in %s, found %r" % (directory, new))
        return new[0], helpers.read_json(os.path.join(new[0], "metadata.json"))

    def single_record(self, directory=None):
        return self.new_record(directory or self.experiment_dir, [])

    def assertCompleteRecord(self, path, metadata, result):
        self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])
        self.assertEqual(metadata["logging_errors"], [])
        self.assertEqual(helpers.read_bytes(os.path.join(path, "stdout.txt")), result.stdout)
        self.assertEqual(helpers.read_bytes(os.path.join(path, "stderr.txt")), result.stderr)
        self.assertEqual(metadata["stdout_size_bytes"], len(result.stdout))
        self.assertEqual(metadata["stderr_size_bytes"], len(result.stderr))
        self.assertEqual(metadata["stdout_sha256"], hashlib.sha256(result.stdout).hexdigest())
        self.assertEqual(metadata["stderr_sha256"], hashlib.sha256(result.stderr).hexdigest())
        self.assertEqual(metadata["invocation_id"], os.path.basename(path))
        self.assertIsNotNone(metadata["finished_at"])
        self.assertIsInstance(metadata["duration_ms"], int)

    def related_fallback_entries(self, offset):
        return [entry for entry in FALLBACK.entries_since(offset)
                if entry.get("project_root") == self.project]


class TransparencyTests(WrapperTestCase):

    def test_outputs_and_exit_status_are_identical(self):
        generator = random.Random(1234)
        cases = [
            (bytes(range(256)) * 3, b"\xff\xfe not UTF-8 \xc3\x28 \x00 end\n", 0),
            (b"", b"game.rl:3:5: error: unknown name\n", 1),
            (b"\x00\x01\x02", b"", 2),
            (bytes(generator.getrandbits(8) for _ in range(4096)),
             bytes(generator.getrandbits(8) for _ in range(4096)), 255),
            (b"", b"", 127),
        ]
        for index, (stdout_data, stderr_data, status) in enumerate(cases):
            with self.subTest(case=index):
                environment = self.environment(FAKE_RLC_EXIT=str(status),
                                               **self.output_files(stdout_data, stderr_data))
                direct = self.run_direct(["game_main.rl", "-g"], environment)
                before = helpers.invocation_dirs(self.experiment_dir)
                wrapped = self.run_wrapped(["game_main.rl", "-g"], environment)
                self.assertSameResult(direct, wrapped)
                self.assertEqual(direct.stdout, stdout_data)
                self.assertEqual(direct.stderr, stderr_data)
                self.assertEqual(direct.returncode, status)
                path, metadata = self.new_record(self.experiment_dir, before)
                self.assertCompleteRecord(path, metadata, wrapped)
                self.assertEqual(metadata["status"], "success" if status == 0 else "failed")
                self.assertEqual(metadata["exit_code"], status)
                self.assertNotIn("signal", metadata)

    def test_large_interleaved_outputs(self):
        environment = self.environment(
            FAKE_RLC_REPEAT="64", **self.output_files(os.urandom(32768), os.urandom(32768)))
        direct = self.run_direct(["game_fuzz.rl", "--fuzzer", "--compile", "--ir"], environment)
        wrapped = self.run_wrapped(["game_fuzz.rl", "--fuzzer", "--compile", "--ir"], environment)
        self.assertSameResult(direct, wrapped)
        self.assertEqual(len(wrapped.stdout), 64 * 32768)
        path, metadata = self.single_record()
        self.assertCompleteRecord(path, metadata, wrapped)

    def test_arguments_stdin_environment_and_cwd_are_passed_through(self):
        arguments = ["game_main.rl", "", "--clang=/opt/clang dir/clang", "it's", 'two "words"',
                     "-g", "-o", "out file", "ünïcödé", "$HOME", "*.rl",
                     b"bytes-\xff-not-utf8", ""]
        environment = self.environment(FAKE_RLC_ECHO="1", FAKE_RLC_MARKER="marker ✓")
        stdin = b"\x00stdin bytes\xff\n"
        cwd = os.path.join(self.root, "another dir")
        os.mkdir(cwd)
        direct = self.run_direct(arguments, environment, stdin=stdin, cwd=cwd)
        wrapped = self.run_wrapped(arguments, environment, stdin=stdin, cwd=cwd)
        self.assertSameResult(direct, wrapped)
        report = json.loads(wrapped.stdout.decode("ascii"))
        expected = [os.fsdecode(argument) for argument in arguments]
        self.assertEqual(report["arguments"], expected)
        self.assertEqual(os.path.realpath(report["cwd"]), os.path.realpath(cwd))
        self.assertEqual(bytes.fromhex(report["stdin_hex"]), stdin)
        self.assertEqual(report["marker"], "marker ✓")
        _, metadata = self.single_record()
        self.assertEqual(metadata["arguments"], expected)
        self.assertEqual(os.path.realpath(metadata["cwd"]), os.path.realpath(cwd))
        self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])

    def test_ignored_signals_stay_ignored(self):
        def ignore_signals():
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)

        environment = self.environment(FAKE_RLC_ECHO="1")
        direct = self.run_direct([], environment, preexec_fn=ignore_signals)
        wrapped = self.run_wrapped([], environment, preexec_fn=ignore_signals)
        self.assertSameResult(direct, wrapped)
        report = json.loads(wrapped.stdout.decode("ascii"))
        self.assertEqual(report["signals"],
                         {"SIGHUP": "ignored", "SIGINT": "ignored", "SIGTERM": "default"})


class SignalTests(WrapperTestCase):

    def test_signal_that_ends_the_compiler_reaches_the_caller(self):
        for name in ("SIGTERM", "SIGUSR1"):
            with self.subTest(signal=name):
                number = getattr(signal, name)
                environment = self.environment(
                    FAKE_RLC_SIGNAL=name, **self.output_files(b"partial IR\n", b"dying\n"))
                direct = self.run_direct(["game.rl"], environment)
                before = helpers.invocation_dirs(self.experiment_dir)
                wrapped = self.run_wrapped(["game.rl"], environment)
                self.assertEqual(direct.returncode, -number)
                self.assertSameResult(direct, wrapped)
                path, metadata = self.new_record(self.experiment_dir, before)
                self.assertCompleteRecord(path, metadata, wrapped)
                self.assertEqual(metadata["status"], "signaled")
                self.assertEqual(metadata["signal"], name)
                self.assertIsNone(metadata["exit_code"])

    def test_signals_sent_to_the_wrapper_are_forwarded(self):
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            with self.subTest(signal=name):
                number = getattr(signal, name)
                ready = os.path.join(self.root, name + ".ready")
                environment = self.environment(FAKE_RLC_READY_FILE=ready, FAKE_RLC_SLEEP="60")
                before = helpers.invocation_dirs(self.experiment_dir)
                process = self.start_wrapped(["game.rl"], environment)
                try:
                    wait_for_file(ready)
                    sent = time.monotonic()
                    process.send_signal(number)
                    stdout_data, stderr_data = process.communicate(timeout=30)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                self.assertEqual(process.returncode, -number)
                self.assertLess(time.monotonic() - sent, 20, "the compiler kept running")
                self.assertEqual((stdout_data, stderr_data), (b"", b""))
                _, metadata = self.new_record(self.experiment_dir, before)
                self.assertEqual(metadata["status"], "signaled")
                self.assertEqual(metadata["signal"], name)
                self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])

    def test_signal_to_the_whole_process_group(self):
        # Like Ctrl-C in a terminal, or Ninja interrupting a job's process group.
        ready = os.path.join(self.root, "group.ready")
        environment = self.environment(FAKE_RLC_READY_FILE=ready, FAKE_RLC_SLEEP="60")
        process = self.start_wrapped(["game.rl"], environment, start_new_session=True)
        try:
            wait_for_file(ready)
            os.killpg(process.pid, signal.SIGINT)
            process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(process.returncode, -signal.SIGINT)
        _, metadata = self.single_record()
        self.assertEqual(metadata["status"], "signaled")
        self.assertEqual(metadata["signal"], "SIGINT")

    def test_running_record_and_snapshot_exist_before_the_compiler_runs(self):
        ready = os.path.join(self.root, "running.ready")
        release = os.path.join(self.root, "running.release")
        environment = self.environment(FAKE_RLC_READY_FILE=ready, FAKE_RLC_WAIT_FILE=release)
        process = self.start_wrapped(["game_main.rl"], environment)
        try:
            wait_for_file(ready)
            path, metadata = self.single_record()
            self.assertEqual(metadata["status"], "running")
            self.assertFalse(metadata["logging_complete"])
            self.assertEqual(metadata["project_snapshot_id"], expected_snapshot_id(self.project))
            snapshot = os.path.join(self.experiment_dir, "snapshots", "project",
                                    metadata["project_snapshot_id"])
            self.assertEqual(sorted(os.listdir(snapshot)), sorted(GAME_SOURCES))
            helpers.write_bytes(release, b"")
            process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(process.returncode, 0)
        metadata = helpers.read_json(os.path.join(path, "metadata.json"))
        self.assertEqual(metadata["status"], "success")
        self.assertTrue(metadata["logging_complete"])


class ConcurrencyTests(WrapperTestCase):

    def test_twenty_concurrent_invocations(self):
        extra = os.path.join(self.root, "shared extra.rl")
        helpers.write_bytes(extra, b"fun shared() -> Int:\n    return 1\n")
        environment = self.environment(
            FAKE_RLC_SLEEP="0.2", **self.output_files(b"out\n", b"err\n"))
        processes = [
            self.start_wrapped(["game_main.rl", extra, "-i", self.project, "-o", "out%d" % index],
                               environment)
            for index in range(20)
        ]
        for process in processes:
            process.communicate(timeout=TIMEOUT)
            self.assertEqual(process.returncode, 0)

        records = helpers.invocation_dirs(self.experiment_dir)
        self.assertEqual(len(records), 20)
        self.assertEqual(len({os.path.basename(path) for path in records}), 20)
        extra_sha = hashlib.sha256(helpers.read_bytes(extra)).hexdigest()
        snapshot_ids = set()
        for path in records:
            metadata = helpers.read_json(os.path.join(path, "metadata.json"))
            self.assertEqual(metadata["status"], "success")
            self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])
            self.assertEqual(metadata["extra_inputs"],
                             [{"original_path": extra, "sha256": extra_sha}])
            snapshot_ids.add(metadata["project_snapshot_id"])
        self.assertEqual(snapshot_ids, {expected_snapshot_id(self.project)})

        snapshots = os.path.join(self.experiment_dir, "snapshots")
        self.assertEqual(os.listdir(os.path.join(snapshots, "project")), list(snapshot_ids))
        stored = os.path.join(snapshots, "project", snapshot_ids.pop())
        for name, data in GAME_SOURCES.items():
            self.assertEqual(helpers.read_bytes(os.path.join(stored, name)), data)
        self.assertEqual(sorted(os.listdir(stored)), sorted(GAME_SOURCES))
        self.assertEqual(os.listdir(os.path.join(snapshots, "extra")), [extra_sha + ".rl"])


class ExperimentIdTests(WrapperTestCase):

    def test_records_without_a_usable_experiment_go_to_unassigned(self):
        uninitialised = "experiment_314159"
        os.mkdir(os.path.join(self.logs, uninitialised))  # directory without experiment.json
        cases = [
            (None, "missing"),
            ("", "missing"),
            (".", "invalid"),
            ("..", "invalid"),
            ("../" + self.experiment_id, "invalid"),
            (self.experiment_id + "/..", "invalid"),
            ("a/b", "invalid"),
            ("experiment_x", "invalid"),
            ("experiment_", "invalid"),
            ("Experiment_1", "invalid"),
            (self.experiment_id + "\n", "invalid"),
            (self.experiment_id + " ", "invalid"),
            ("experiment_١", "invalid"),
            ("experiment_271828182", "not_initialized"),
            (uninitialised, "not_initialized"),
        ]
        unassigned = os.path.join(self.logs, "unassigned")
        for value, issue in cases:
            with self.subTest(value=value):
                environment = self.environment(EXPERIMENT_ID=value)
                before = helpers.invocation_dirs(unassigned)
                result = self.run_wrapped(["game.rl"], environment)
                self.assertEqual((result.returncode, result.stderr), (0, b""))
                path, metadata = self.new_record(unassigned, before)
                self.assertEqual(metadata["experiment_id_issue"], issue)
                self.assertEqual(metadata["experiment_id"], value)
                self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])
                self.assertTrue(os.path.isdir(os.path.join(
                    unassigned, "snapshots", "project", metadata["project_snapshot_id"])))
        self.assertEqual(helpers.invocation_dirs(self.experiment_dir), [])
        self.assertEqual(helpers.invocation_dirs(os.path.join(self.logs, uninitialised)), [])
        self.assertFalse(os.path.exists(os.path.join(self.logs, "experiment_271828182")))

    def test_valid_experiment_id(self):
        self.run_wrapped(["game.rl"], self.environment())
        _, metadata = self.single_record()
        self.assertEqual(metadata["experiment_id"], self.experiment_id)
        self.assertIsNone(metadata["experiment_id_issue"])
        self.assertFalse(os.path.exists(os.path.join(self.logs, "unassigned")))


class LoggingFailureTests(WrapperTestCase):

    def test_unwritable_log_directory(self):
        environment = self.environment(
            FAKE_RLC_EXIT="3", **self.output_files(b"some output\n", b"an error\n"))
        direct = self.run_direct(["game_main.rl"], environment)
        offset = FALLBACK.size()
        with helpers.unwritable_log_dir(self.logs) as log_dir:
            options = ["--real-rlc", self.fake, "--log-dir", log_dir,
                       "--project-root", self.project]
            wrapped = self.run_wrapped(["game_main.rl"], environment, options=options)
        self.assertSameResult(direct, wrapped)  # also: nothing extra on stderr
        entries = self.related_fallback_entries(offset)
        self.assertTrue(entries, "no fallback error log entry for this project")
        for entry in entries:
            self.assertEqual(
                set(entry), {"timestamp", "experiment_id", "invocation_id", "project_root",
                             "message"})
            self.assertEqual(entry["experiment_id"], self.experiment_id)

    def test_output_file_write_failure(self):
        for failing in ("stdout.txt", "stderr.txt"):
            with self.subTest(failing=failing):
                environment = self.environment(
                    FAKE_RLC_EXIT="4", **self.output_files(b"stdout bytes\n", b"stderr bytes\n"))
                direct = self.run_direct(["game_main.rl"], environment)
                before = helpers.invocation_dirs(self.experiment_dir)
                wrapped = self.run_wrapped(["game_main.rl"], environment, failing_file=failing)
                self.assertSameResult(direct, wrapped)
                path, metadata = self.new_record(self.experiment_dir, before)
                self.assertEqual(metadata["status"], "failed")
                self.assertEqual(metadata["exit_code"], 4)
                self.assertFalse(metadata["logging_complete"])
                self.assertEqual(len(metadata["logging_errors"]), 1)
                self.assertIn(failing, metadata["logging_errors"][0])
                self.assertFalse(os.path.exists(os.path.join(path, failing)))
                other = "stderr.txt" if failing == "stdout.txt" else "stdout.txt"
                self.assertTrue(os.path.exists(os.path.join(path, other)))
                errors = helpers.read_json_lines(os.path.join(self.logs, "monitor_errors.log"))
                self.assertTrue(any(entry["invocation_id"] == metadata["invocation_id"]
                                    and failing in entry["message"] for entry in errors))

    def test_missing_log_dir(self):
        environment = self.environment(**self.output_files(b"out\n", b"err\n"))
        direct = self.run_direct(["game_main.rl"], environment)
        offset = FALLBACK.size()
        wrapped = self.run_wrapped(["game_main.rl"], environment,
                                   options=["--real-rlc", self.fake,
                                            "--project-root", self.project])
        self.assertSameResult(direct, wrapped)
        self.assertEqual(sorted(os.listdir(self.logs)), [self.experiment_id])
        self.assertEqual(os.listdir(self.experiment_dir), ["experiment.json"])
        entries = self.related_fallback_entries(offset)
        self.assertEqual(len(entries), 1)
        self.assertIn("--log-dir", entries[0]["message"])

    def test_missing_project_root(self):
        environment = self.environment(**self.output_files(b"out\n", b"err\n"))
        direct = self.run_direct(["game_main.rl"], environment)
        wrapped = self.run_wrapped(["game_main.rl"], environment,
                                   options=["--real-rlc", self.fake, "--log-dir", self.logs])
        self.assertSameResult(direct, wrapped)
        path, metadata = self.single_record()
        self.assertEqual(metadata["status"], "success")
        self.assertFalse(metadata["logging_complete"])
        self.assertIsNone(metadata["project_snapshot_id"])
        self.assertIsNone(metadata["project_root"])
        self.assertTrue(any("--project-root" in error for error in metadata["logging_errors"]))
        self.assertEqual(helpers.read_bytes(os.path.join(path, "stdout.txt")), b"out\n")
        errors = helpers.read_json_lines(os.path.join(self.logs, "monitor_errors.log"))
        self.assertTrue(any(entry["experiment_id"] == self.experiment_id
                            and "--project-root" in entry["message"] for entry in errors))


class ConfigurationErrorTests(WrapperTestCase):

    def assertConfigurationError(self, result, fragment):
        self.assertEqual(result.returncode, 127)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"configuration error", result.stderr)
        self.assertIn(fragment.encode(), result.stderr)
        path, metadata = self.single_record()
        self.assertEqual(metadata["status"], "wrapper_error")
        self.assertFalse(metadata["logging_complete"])
        self.assertTrue(any(fragment in error for error in metadata["logging_errors"]))
        helpers.remove_tree(path)

    def options_with(self, real_rlc):
        options = self.default_options()
        options[1] = real_rlc
        return options

    def test_missing_or_non_executable_real_compiler(self):
        not_executable = os.path.join(self.bin_dir, "not-executable")
        helpers.write_bytes(not_executable, b"#!/bin/sh\nexit 0\n")
        os.chmod(not_executable, 0o644)
        for real_rlc in (os.path.join(self.bin_dir, "missing-rlc"), not_executable, self.bin_dir):
            with self.subTest(real_rlc=real_rlc):
                result = self.run_wrapped(["game.rl"], self.environment(),
                                          options=self.options_with(real_rlc))
                self.assertConfigurationError(result, "does not exist or is not executable")

    def test_real_rlc_option_absent(self):
        result = self.run_wrapped(["game.rl"], self.environment(),
                                  options=["--log-dir", self.logs, "--project-root", self.project])
        self.assertConfigurationError(result, "--real-rlc is missing")

    def test_recursion_is_refused(self):
        ready = os.path.join(self.root, "must-not-run.ready")
        link_to_wrapper = os.path.join(self.bin_dir, "rlc-link-to-wrapper")
        os.symlink(WRAPPER, link_to_wrapper)
        monitored_dir = os.path.join(self.root, "build_cmake")
        os.mkdir(monitored_dir)
        monitored = os.path.join(monitored_dir, "rlc-monitored")
        helpers.write_script(monitored, "#!/bin/sh\nexec %s \"$@\"\n" % helpers.shell_quote(self.fake))
        link_to_monitored = os.path.join(self.bin_dir, "rlc-link-to-monitored")
        os.symlink(monitored, link_to_monitored)
        for real_rlc in (WRAPPER, link_to_wrapper, monitored, link_to_monitored):
            with self.subTest(real_rlc=real_rlc):
                result = self.run_wrapped(["game.rl"], self.environment(FAKE_RLC_READY_FILE=ready),
                                          options=self.options_with(real_rlc))
                self.assertConfigurationError(result, "recursively")
                self.assertFalse(os.path.exists(ready), "a compiler was run")

    def test_configuration_error_without_log_dir(self):
        offset = FALLBACK.size()
        result = self.run_wrapped(
            ["game.rl"], self.environment(),
            options=["--real-rlc", os.path.join(self.bin_dir, "missing-rlc"),
                     "--project-root", self.project])
        self.assertEqual(result.returncode, 127)
        self.assertIn(b"configuration error", result.stderr)
        entries = self.related_fallback_entries(offset)
        self.assertEqual(len(entries), 1)
        self.assertIn("configuration error", entries[0]["message"])


class SnapshotTests(WrapperTestCase):

    def test_snapshot_id_is_the_same_for_every_call_style(self):
        stdlib = os.path.join(self.root, "stdlib")
        os.mkdir(stdlib)
        calls = [
            (self.project, ["game_main.rl", "--clang=/usr/bin/clang", "-g", "-o", "result/game"]),
            (self.root, [os.path.join(self.project, "game_fuzz.rl"), "-i", self.project,
                         "-g", "--fuzzer", "--compile", "--ir"]),
            (self.project, ["game_test.rl", "--python", "-o", "/tmp/out/wrapper.py", "",
                            "-i", stdlib, ""]),
        ]
        for cwd, arguments in calls:
            self.run_wrapped(arguments, self.environment(), cwd=cwd)
        records = helpers.invocation_dirs(self.experiment_dir)
        self.assertEqual(len(records), 3)
        for path in records:
            metadata = helpers.read_json(os.path.join(path, "metadata.json"))
            self.assertEqual(metadata["project_snapshot_id"], expected_snapshot_id(self.project))
            self.assertEqual(metadata["extra_inputs"], [])
            self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])
        self.assertEqual(len(os.listdir(os.path.join(self.experiment_dir, "snapshots", "project"))), 1)

    def test_snapshot_follows_content_not_modification_time(self):
        game = os.path.join(self.project, "game.rl")

        def snapshot_of_next_call():
            before = helpers.invocation_dirs(self.experiment_dir)
            self.run_wrapped(["game.rl"], self.environment())
            return self.new_record(self.experiment_dir, before)[1]["project_snapshot_id"]

        version_a = snapshot_of_next_call()
        os.utime(game, (time.time() + 3600, time.time() + 3600))
        self.assertEqual(snapshot_of_next_call(), version_a)
        helpers.write_bytes(game, b"fun answer() -> Int:\n    return 41\n")
        version_b = snapshot_of_next_call()
        self.assertNotEqual(version_b, version_a)
        helpers.write_bytes(game, GAME_SOURCES["game.rl"])  # A -> B -> A
        self.assertEqual(snapshot_of_next_call(), version_a)
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.experiment_dir, "snapshots", "project"))),
            sorted({version_a, version_b}))

    def test_extra_inputs_and_include_directories(self):
        stdlib = os.path.join(self.root, "stdlib")
        os.mkdir(stdlib)
        learn = os.path.join(stdlib, "learn.rl")
        helpers.write_bytes(learn, b"# learn.rl\n")
        generated_dir = os.path.join(self.root, "tmp")
        os.mkdir(generated_dir)
        generated = os.path.join(generated_dir, "generated.rl")
        helpers.write_bytes(generated, b"# generated input\n")
        missing = os.path.join(self.root, "missing.rl")
        other_include = os.path.join(self.root, "other include")
        arguments = ["game.rl", learn, generated, missing, learn,
                     "-o", os.path.join(self.root, "output.rl"),
                     "-i", self.project, "-i=" + stdlib, "--i", other_include,
                     "--i=" + os.path.join(self.project, "traces"), "-i", "relative include"]
        result = self.run_wrapped(arguments, self.environment())
        self.assertEqual(result.returncode, 0)
        _, metadata = self.single_record()
        sha = {path: hashlib.sha256(helpers.read_bytes(path)).hexdigest()
               for path in (learn, generated)}
        self.assertEqual(metadata["extra_inputs"], [
            {"original_path": learn, "sha256": sha[learn]},
            {"original_path": generated, "sha256": sha[generated]},
            {"original_path": missing, "sha256": None},
        ])
        self.assertEqual(metadata["include_dirs_outside_project"], [stdlib, other_include])
        self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])
        extra_dir = os.path.join(self.experiment_dir, "snapshots", "extra")
        self.assertEqual(sorted(os.listdir(extra_dir)), sorted(value + ".rl" for value in sha.values()))
        self.assertEqual(helpers.read_bytes(os.path.join(extra_dir, sha[learn] + ".rl")),
                         b"# learn.rl\n")

    def test_unreadable_project_root(self):
        options = ["--real-rlc", self.fake, "--log-dir", self.logs,
                   "--project-root", os.path.join(self.root, "no such project")]
        result = self.run_wrapped(["game.rl"], self.environment(), options=options)
        self.assertEqual(result.returncode, 0)
        _, metadata = self.single_record()
        self.assertFalse(metadata["logging_complete"])
        self.assertIsNone(metadata["project_snapshot_id"])
        self.assertTrue(any("project snapshot failed" in e for e in metadata["logging_errors"]))


class LauncherScriptTests(WrapperTestCase):

    def test_launchers_generated_like_cmake_preserve_arguments(self):
        # build_cmake/rlc-monitored and build_cmake/rlc-with-clang as the modified
        # CMakeLists.txt writes them, in a directory whose name needs quoting.
        build = os.path.join(self.root, "build dir 'quoted'")
        os.mkdir(build)
        monitored = os.path.join(build, "rlc-monitored")
        helpers.write_script(monitored, "#!/bin/sh\nexec %s -I %s --real-rlc %s --log-dir %s "
                             "--project-root %s -- \"$@\"\n"
                             % tuple(helpers.shell_quote(value) for value in
                                     (sys.executable, WRAPPER, self.fake, self.logs, self.project)))
        clang = "/opt/clang's dir/clang"
        driver = os.path.join(build, "rlc-with-clang")
        helpers.write_script(driver, "#!/bin/sh\nexec %s %s \"$@\"\n"
                             % (helpers.shell_quote(monitored), helpers.shell_quote("--clang=" + clang)))
        arguments = ["game_main.rl", "", "it's", 'two "words"', "-o", "x y", ""]
        environment = self.environment(FAKE_RLC_ECHO="1")
        direct = self.run_direct(["--clang=" + clang] + arguments, environment)
        through = subprocess.run([driver] + arguments, input=b"", env=environment,
                                 cwd=self.project, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=TIMEOUT)
        self.assertSameResult(direct, through)
        report = json.loads(through.stdout.decode("ascii"))
        self.assertEqual(report["arguments"], ["--clang=" + clang] + arguments)
        _, metadata = self.single_record()
        self.assertEqual(metadata["arguments"], ["--clang=" + clang] + arguments)
        self.assertEqual(metadata["real_rlc"], self.fake)
        self.assertTrue(metadata["logging_complete"], metadata["logging_errors"])


if __name__ == "__main__":
    unittest.main()
