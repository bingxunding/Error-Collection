#!/usr/bin/env python3
"""Integration tests for the RLC monitor. They need native Linux x86_64.

Run from the Error Collection directory, with the Conda environment created
from environment.yml activated:

    python3 tests/integration/run_integration.py --nsr "$NSR"
    python3 tests/integration/run_integration.py --nsr "$NSR" --only 4 7
    python3 tests/integration/run_integration.py --nsr "$NSR" --keep

The current Non-Specific Repository is selected by --nsr, RULEBOOK_NSR_DIR,
or the default sibling rulebook_project/Non-Specific Repository directory
(in that order). CMakeLists.txt and AGENTS.md are read from this repository.
The original fixture in tests/fixtures/nsr_original/ remains the baseline
and supplies the other test inputs. All test project modifications take
place in a new temporary directory, removed unless --keep is given.

Exit status: 0 if every selected test passed, 1 if any failed, 2 for usage
errors, 77 if the tests were skipped (not Linux x86_64, or no Conda environment).
"""

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
EC_DIR = os.path.dirname(os.path.dirname(HERE))
MONITOR_DIR = os.path.join(EC_DIR, "rlc_monitor")
FIXTURE_NSR = os.path.join(EC_DIR, "tests", "fixtures", "nsr_original")
DEFAULT_NSR_DIR = os.path.join(os.path.dirname(EC_DIR), "rulebook_project",
                               "Non-Specific Repository")
WRAPPER = os.path.join(MONITOR_DIR, "rlc_wrapper.py")
LAUNCHER = os.path.join(MONITOR_DIR, "run_experiment.py")

sys.path.insert(0, MONITOR_DIR)
import rlc_wrapper  # noqa: E402
import run_experiment  # noqa: E402

SKIP_STATUS = 77
CONFIGURE_TIMEOUT = 600
BUILD_TIMEOUT = 3600
EXPERIMENT_ID = "experiment_1"
GENERATED_FILES = ("build.ninja", "CTestTestfile.cmake", "rlc-with-clang")
BACKTRACE_LINE = re.compile(rb"CMakeLists\.txt;([0-9]+);add_test")
BROKEN_SOURCE = b"\nfun broken_on_purpose( -> Int:\n"
# CTest 4 prints "100% tests passed out of 5"; older versions add ", 0 tests failed".
FIVE_PASSED = re.compile(r"100% tests passed(, 0 tests failed)? out of 5")
ADDR_NO_RANDOMIZE = 0x0040000


class Failure(Exception):
    """A test failed; the message lists the failed expectations."""


class Checks:
    """Collect the failed expectations of one test."""

    def __init__(self):
        self.failures = []

    def expect(self, condition, message):
        if not condition:
            self.failures.append(message)
        return bool(condition)

    def require(self, condition, message):
        """Like expect, but stop the test: later steps depend on this one."""
        if not condition:
            raise Failure("\n".join(self.failures + [message]))

    def finish(self):
        if self.failures:
            raise Failure("\n".join(self.failures))


class Session:
    """Paths and tools shared by the tests."""

    def __init__(self, root, nsr_dir):
        self.root = root
        self.nsr_dir = nsr_dir
        self.prefix = os.environ["CONDA_PREFIX"]
        self.real_rlc = os.path.join(self.prefix, "bin", "rlc")
        self.cmake = shutil.which("cmake")
        self.counter = 0
        self.monitored = None  # the shared monitored project of tests 4, 5 and 11

    def new_dir(self, name):
        self.counter += 1
        path = os.path.join(self.root, "%02d-%s" % (self.counter, name))
        os.makedirs(path)
        return path

    def tool(self, name):
        return os.path.join(self.prefix, "bin", name)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def say(message):
    print(message)
    sys.stdout.flush()


def run(command, environment=None, cwd=None, timeout=CONFIGURE_TIMEOUT, stdin=b"", **options):
    return subprocess.run(command, env=environment, cwd=cwd, input=stdin,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                          **options)


def without_aslr():
    """preexec_fn: disable address space layout randomisation (Linux personality).

    RLC's output order depends on memory addresses: with randomisation, two
    direct compilations of the same source can emit functions in a different
    order. With it disabled, a direct and a monitored call can be compared byte
    for byte. Children (the wrapper and the compiler) inherit the setting.
    """
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        current = libc.personality(0xFFFFFFFF)
        if current != -1:
            libc.personality(current | ADDR_NO_RANDOMIZE)
    except Exception:
        pass


def aslr_control_available():
    try:
        return hasattr(ctypes.CDLL(None), "personality")
    except OSError:
        return False


def output_text(completed):
    """stdout and stderr as one string with whitespace collapsed (CMake re-wraps messages)."""
    return " ".join((completed.stdout + completed.stderr).decode("utf-8", "replace").split())


def tail(completed, lines=30):
    text = (completed.stdout + completed.stderr).decode("utf-8", "replace")
    return "\n".join(text.splitlines()[-lines:])


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def write_bytes(path, data):
    with open(path, "wb") as handle:
        handle.write(data)


def append_bytes(path, data):
    with open(path, "ab") as handle:
        handle.write(data)


def clean_environment():
    """The current environment without any monitor or compiler selection variables."""
    environment = dict(os.environ)
    for name in list(environment):
        if name.startswith("RLC_MONITOR_") or name in ("RULEBOOK_RLC", "EXPERIMENT_ID"):
            del environment[name]
    return environment


def monitored_environment(log_dir, experiment_id=EXPERIMENT_ID, **extra):
    environment = clean_environment()
    environment.update({"RLC_MONITOR_WRAPPER": WRAPPER, "RLC_MONITOR_LOG_DIR": log_dir,
                        "EXPERIMENT_ID": experiment_id})
    environment.update(extra)
    return environment


def make_project(session, directory, cmakelists="modified", traces=1):
    """The Kuhn Poker fixture, with the original or current NSR CMakeLists.txt."""
    run_experiment.assemble_example_project(FIXTURE_NSR, directory)
    if cmakelists == "modified":
        shutil.copyfile(os.path.join(session.nsr_dir, "CMakeLists.txt"),
                        os.path.join(directory, "CMakeLists.txt"))
    trace_dir = os.path.join(directory, "traces")
    for number in range(2, traces + 1):
        for suffix in (".trace.txt", ".expected.txt"):
            shutil.copyfile(os.path.join(trace_dir, "game1" + suffix),
                            os.path.join(trace_dir, "game%d%s" % (number, suffix)))
    return directory


def make_nsr(session, directory):
    """A temporary fixture NSR with the current NSR's two integrated files."""
    shutil.copytree(FIXTURE_NSR, directory)
    for name in ("CMakeLists.txt", "AGENTS.md"):
        shutil.copyfile(os.path.join(session.nsr_dir, name), os.path.join(directory, name))
    return directory


def make_logs(base, experiment_id=EXPERIMENT_ID):
    """A log directory with one initialised experiment (as the launcher would create it)."""
    logs = os.path.join(base, "logs")
    os.makedirs(os.path.join(logs, experiment_id))
    rlc_wrapper.write_json_atomic(os.path.join(logs, experiment_id, "experiment.json"),
                                  {"experiment_id": experiment_id, "integration_test": True})
    return logs


def configure(session, project, build_dir, environment, *arguments):
    return run([session.cmake, "-S", project, "-B", build_dir, "-G", "Ninja"] + list(arguments),
               environment, cwd=project, timeout=CONFIGURE_TIMEOUT)


def build(session, project, build_dir, environment, target=None):
    command = [session.cmake, "--build", build_dir]
    if target:
        command += ["--target", target]
    return run(command, environment, cwd=project, timeout=BUILD_TIMEOUT)


def cache_of(build_dir):
    return run_experiment.read_cmake_cache(os.path.join(build_dir, "CMakeCache.txt"))


def five_tests_passed(build_dir):
    try:
        with open(os.path.join(build_dir, "temp", "test", "ctest.log"), errors="replace") as handle:
            return FIVE_PASSED.search(handle.read()) is not None
    except OSError:
        return False


def invocation_records(log_dir, experiment_id=EXPERIMENT_ID):
    """Return ([(record path, metadata)], problems) for an experiment directory."""
    directory = os.path.join(log_dir, experiment_id)
    records, problems = run_experiment.list_invocation_records(directory)
    return [(os.path.join(directory, name), metadata) for name, metadata in records], problems


def parse_exports(text):
    variables = {}
    for line in text.splitlines():
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) == 2 and parts[0] == "export" and "=" in parts[1]:
            name, _, value = parts[1].partition("=")
            variables[name] = value
    return variables


def launcher(*arguments, timeout=BUILD_TIMEOUT):
    return run([sys.executable, LAUNCHER] + list(arguments), clean_environment(),
               cwd=EC_DIR, timeout=timeout)


def processes_referencing(text):
    """(pid, command line) of the processes whose command line contains text."""
    found = []
    if os.path.isdir("/proc"):
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == os.getpid():
                continue
            try:
                raw = read_bytes("/proc/%s/cmdline" % name)
            except OSError:
                continue
            if text.encode() in raw:
                found.append((int(name), raw.replace(b"\0", b" ").decode("utf-8", "replace")))
    else:  # not used on Linux; lets the helper work elsewhere
        listing = subprocess.run(["ps", "-axo", "pid=,command="], stdout=subprocess.PIPE)
        for line in listing.stdout.decode("utf-8", "replace").splitlines():
            pid, _, command = line.strip().partition(" ")
            if text in command and pid.isdigit() and int(pid) != os.getpid():
                found.append((int(pid), command))
    return found


def wait_until_gone(text, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        remaining = processes_referencing(text)
        if not remaining or time.monotonic() > deadline:
            return remaining
        time.sleep(0.2)


class FallbackWatch:
    """New entries of the fixed fallback error log since this object was created."""

    def __init__(self):
        self.path = rlc_wrapper.fallback_error_log_path()
        self.offset = run_experiment.file_size(self.path)

    def related(self, root):
        entries, _, _ = run_experiment.read_error_log_entries(self.path, self.offset)
        return [entry for entry in entries if entry.get("project_root")
                and run_experiment.path_within(entry["project_root"], root)]


@contextlib.contextmanager
def unwritable_directory(path):
    """Make a log directory unwritable for the wrapper during the block.

    Permission bits do not restrict root, so as root the directory is moved
    aside and replaced by a regular file, under which nothing can be created.
    """
    if os.geteuid() == 0:
        moved = path + ".moved-aside"
        os.rename(path, moved)
        write_bytes(path, b"the log directory is temporarily replaced by this file\n")
        try:
            yield "replaced by a regular file (running as root)"
        finally:
            os.unlink(path)
            os.rename(moved, path)
        return
    modes = []
    for root, _, files in os.walk(path):
        for target in [root] + [os.path.join(root, name) for name in files]:
            modes.append((target, stat.S_IMODE(os.lstat(target).st_mode)))
    for target, mode in modes:
        os.chmod(target, mode & ~0o222)
    try:
        yield "made read-only with chmod"
    finally:
        for target, mode in modes:
            os.chmod(target, mode)


def replace_prefix(argument, old, new):
    if argument == old or argument.startswith(old + os.sep):
        return new + argument[len(old):]
    return argument


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_transparency(session):
    """Direct and monitored calls of the real compiler give identical bytes and exit status.

    All calls run with address space randomisation disabled, and RLC is first
    called directly twice: only if those two calls agree is a difference
    between the direct and the monitored call attributed to the monitor.
    """
    checks = Checks()
    base = session.new_dir("transparency")
    project = make_project(session, os.path.join(base, "project"))
    logs = make_logs(base)
    build_dir = os.path.join(project, "build_cmake")
    environment = monitored_environment(logs)
    configured = configure(session, project, build_dir, environment)
    checks.require(configured.returncode == 0, "configuration failed:\n" + tail(configured))
    monitored = os.path.join(build_dir, "rlc-monitored")
    clang = cache_of(build_dir)["CLANG"]
    binary = os.path.join(base, "game-binary")
    randomisation = ("disabled for these calls" if aslr_control_available()
                     else "cannot be disabled on this system")
    say("    address space randomisation: %s" % randomisation)
    calls = (
        ("compile", [os.path.join(project, "game_main.rl"), "--clang=" + clang, "-g", "-o", binary]),
        ("fuzzer IR", [os.path.join(project, "game_fuzz.rl"), "-i", project, "-g", "--fuzzer",
                       "--compile", "--ir"]),
    )
    for variant in ("correct", "broken"):
        if variant == "broken":
            append_bytes(os.path.join(project, "game.rl"), BROKEN_SOURCE)
        for name, arguments in calls:
            results = []
            for entry in (session.real_rlc, session.real_rlc, monitored):
                if os.path.exists(binary):
                    os.unlink(binary)
                results.append(run([entry] + arguments, environment, cwd=project, timeout=1200,
                                   preexec_fn=without_aslr))
            direct, direct_again, wrapped = results
            label = "%s source, %s" % (variant, name)
            reproducible = (direct.returncode, direct.stdout, direct.stderr) == (
                direct_again.returncode, direct_again.stdout, direct_again.stderr)
            if not reproducible:
                checks.expect(False, "%s: RLC itself is not reproducible: two direct calls differ "
                              "(stdout %s, stderr %s; address randomisation %s), so a byte "
                              "comparison cannot attribute differences to the monitor"
                              % (label, "same" if direct.stdout == direct_again.stdout else "differs",
                                 "same" if direct.stderr == direct_again.stderr else "differs",
                                 randomisation))
            checks.expect(direct.returncode == wrapped.returncode,
                          "%s: exit status %d direct, %d monitored"
                          % (label, direct.returncode, wrapped.returncode))
            if reproducible:
                checks.expect(direct.stdout == wrapped.stdout, "%s: stdout differs (%d vs %d bytes)"
                              % (label, len(direct.stdout), len(wrapped.stdout)))
            checks.expect(direct.stderr == wrapped.stderr, "%s: stderr differs (%d vs %d bytes)"
                          % (label, len(direct.stderr), len(wrapped.stderr)))
            if variant == "correct":
                checks.expect(direct.returncode == 0, "%s: the compiler failed:\n%s"
                              % (label, direct.stderr.decode("utf-8", "replace")[-2000:]))
            else:
                checks.expect(direct.returncode != 0 and direct.stderr,
                              "%s: the broken source did not produce an error" % label)
            say("    %s: exit %d, stdout %d bytes, stderr %d bytes; direct calls %s"
                % (label, wrapped.returncode, len(wrapped.stdout), len(wrapped.stderr),
                   "reproducible" if reproducible else "NOT reproducible"))
    records, problems = invocation_records(logs)
    checks.expect(len(records) == 4 and not problems,
                  "expected 4 records of the monitored calls, found %d %s" % (len(records), problems))
    checks.finish()


def test_disabled_monitor_leaves_build_unchanged(session):
    """With the monitor disabled, the build files match those of the original CMakeLists.txt."""
    checks = Checks()
    base = session.new_dir("disabled")
    project = make_project(session, os.path.join(base, "project"), cmakelists="original")
    logs = make_logs(base)
    original = os.path.join(FIXTURE_NSR, "CMakeLists.txt")
    modified = os.path.join(session.nsr_dir, "CMakeLists.txt")
    variants = (
        ("no monitor variables", "build_cmake", clean_environment(), []),
        ("-DRLC_MONITOR_ENABLED=OFF with monitor variables set", "build_off",
         monitored_environment(logs), ["-DRLC_MONITOR_ENABLED=OFF"]),
    )
    for description, build_name, environment, arguments in variants:
        build_dir = os.path.join(project, build_name)
        generated = {}
        for label, source in (("original", original), ("modified", modified)):
            shutil.rmtree(build_dir, ignore_errors=True)
            shutil.copyfile(source, os.path.join(project, "CMakeLists.txt"))
            configured = configure(session, project, build_dir, environment, *arguments)
            checks.require(configured.returncode == 0, "%s, %s CMakeLists.txt: configuration "
                           "failed:\n%s" % (description, label, tail(configured)))
            generated[label] = {name: read_bytes(os.path.join(build_dir, name))
                                for name in GENERATED_FILES}
            if label == "modified":
                checks.expect("RLC monitor: disabled" in output_text(configured),
                              "%s: no 'RLC monitor: disabled' status line" % description)
                checks.expect(not os.path.exists(os.path.join(build_dir, "rlc-monitored")),
                              "%s: rlc-monitored exists" % description)
        for name in ("build.ninja", "rlc-with-clang"):
            checks.expect(generated["original"][name] == generated["modified"][name],
                          "%s: %s differs from the original" % (description, name))
        before = generated["original"]["CTestTestfile.cmake"]
        after = generated["modified"]["CTestTestfile.cmake"]
        normalise = lambda data: BACKTRACE_LINE.sub(b"CMakeLists.txt;<line>;add_test", data)
        checks.expect(normalise(before) == normalise(after),
                      "%s: CTestTestfile.cmake differs beyond the add_test line numbers" % description)
        moved = [(old.decode(), new.decode()) for old, new in
                 zip(BACKTRACE_LINE.findall(before), BACKTRACE_LINE.findall(after))]
        say("    %s: build.ninja and rlc-with-clang identical; CTestTestfile.cmake identical "
            "except add_test lines %s" % (description, ", ".join("%s->%s" % m for m in moved)))

    build_dir = os.path.join(project, "build_cmake")
    shutil.copyfile(modified, os.path.join(project, "CMakeLists.txt"))
    built = build(session, project, build_dir, clean_environment(), "verify_all")
    checks.expect(built.returncode == 0 and five_tests_passed(build_dir),
                  "verify_all with the monitor disabled did not pass 5/5:\n" + tail(built))
    checks.finish()


def test_configuration_rules(session):
    """Every row of the RULEBOOK_RLC table (3.1 A) and the monitor table (3.1 B)."""
    checks = Checks()
    base = session.new_dir("configuration")
    project = make_project(session, os.path.join(base, "project"))
    logs = make_logs(base)
    monitor = {"RLC_MONITOR_WRAPPER": WRAPPER, "RLC_MONITOR_LOG_DIR": logs}
    builds = iter(range(1, 1000))

    def fresh_build():
        return os.path.join(base, "build-%02d" % next(builds))

    def environment(**variables):
        result = clean_environment()
        result.update(variables)
        return result

    def attempt(row, build_dir, variables, arguments=(), succeeds=True, message=None):
        configured = configure(session, project, build_dir, environment(**variables), *arguments)
        text = output_text(configured)
        ok = (configured.returncode == 0) == succeeds and (message is None or message in text)
        checks.expect(ok, "%s: expected %s%s; exit status %d:\n%s"
                      % (row, "success" if succeeds else "a configuration error",
                         " mentioning %r" % message if message else "", configured.returncode,
                         tail(configured, 12)))
        return text

    # Table A: the real compiler.
    alternative = os.path.join(base, "alternative bin")
    os.mkdir(alternative)
    alternative_rlc = os.path.join(alternative, "rlc")
    os.symlink(session.real_rlc, alternative_rlc)
    other_rlc = os.path.join(base, "other-rlc")
    write_bytes(other_rlc, ("#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(session.real_rlc)).encode())
    os.chmod(other_rlc, 0o755)
    not_executable = os.path.join(base, "not-executable-rlc")
    write_bytes(not_executable, b"#!/bin/sh\n")
    real_stdlib = None

    build_a1 = fresh_build()
    attempt("A1 RULEBOOK_RLC unset, nothing cached", build_a1, {})
    cache = cache_of(build_a1)
    checks.expect(cache.get("RLC") == session.real_rlc,
                  "A1: RLC is %r, not %s" % (cache.get("RLC"), session.real_rlc))
    real_stdlib = cache.get("RLC_STDLIB")
    build_a2 = fresh_build()
    attempt("A2 RULEBOOK_RLC set, nothing cached", build_a2, {"RULEBOOK_RLC": alternative_rlc})
    cache = cache_of(build_a2)
    checks.expect(cache.get("RLC") == alternative_rlc, "A2: RLC is %r" % cache.get("RLC"))
    checks.expect(cache.get("RLC_STDLIB") == real_stdlib,
                  "A2: RLC_STDLIB %r is not derived from the real compiler (%r)"
                  % (cache.get("RLC_STDLIB"), real_stdlib))
    attempt("A1 RULEBOOK_RLC unset, RLC cached", build_a2, {})
    checks.expect(cache_of(build_a2).get("RLC") == alternative_rlc, "A1: the cached RLC changed")
    attempt("A2 RULEBOOK_RLC missing", fresh_build(),
            {"RULEBOOK_RLC": os.path.join(base, "missing-rlc")}, succeeds=False,
            message="not an executable file")
    attempt("A2 RULEBOOK_RLC not executable", fresh_build(), {"RULEBOOK_RLC": not_executable},
            succeeds=False, message="not an executable file")
    attempt("A2 RULEBOOK_RLC relative", fresh_build(), {"RULEBOOK_RLC": "bin/rlc"},
            succeeds=False, message="must be an absolute path")
    attempt("A3 RULEBOOK_RLC with the cached realpath", build_a2,
            {"RULEBOOK_RLC": os.path.realpath(session.real_rlc)})
    attempt("A4 RULEBOOK_RLC with another realpath", build_a2, {"RULEBOOK_RLC": other_rlc},
            succeeds=False, message="configure a new build directory")
    checks.expect(cache_of(build_a2).get("RLC") == alternative_rlc, "A4: the cached RLC changed")

    # Table B: the monitor switch.
    build_b = fresh_build()
    text = attempt("B3 both settings, nothing cached", build_b, monitor)
    checks.expect("RLC monitor: enabled (wrapper=%s, log dir=%s)" % (WRAPPER, logs) in text,
                  "B3: no 'RLC monitor: enabled (...)' status line")
    cache = cache_of(build_b)
    checks.expect(cache.get("RLC_MONITOR_ENABLED") == "ON"
                  and cache.get("RLC_MONITOR_WRAPPER") == WRAPPER
                  and cache.get("RLC_MONITOR_LOG_DIR") == logs,
                  "B3: the cache does not hold the monitor settings: %r"
                  % {k: v for k, v in cache.items() if k.startswith("RLC_MONITOR")})
    launcher_path = os.path.join(build_b, "rlc-monitored")
    mode = os.stat(launcher_path).st_mode if os.path.exists(launcher_path) else 0
    checks.expect(mode & stat.S_IXUSR and mode & stat.S_IXGRP and mode & stat.S_IXOTH,
                  "C: rlc-monitored is missing or not executable (mode %o)" % mode)
    driver = read_bytes(os.path.join(build_b, "rlc-with-clang")).decode()
    checks.expect(shlex.quote(launcher_path) in driver or ("'%s'" % launcher_path) in driver,
                  "D: rlc-with-clang does not run rlc-monitored:\n" + driver)
    attempt("B2 ON in the cache, no environment", build_b, {}, message="RLC monitor: enabled")
    attempt("B2 ON in the cache, conflicting environment", build_b,
            {"RLC_MONITOR_LOG_DIR": os.path.join(base, "other logs")}, succeeds=False,
            message="Configure a new build directory")
    attempt("B1 OFF in the cache, environment ignored", build_b, monitor,
            ["-DRLC_MONITOR_ENABLED=OFF"], message="RLC monitor: disabled (RLC_MONITOR_ENABLED=OFF")
    checks.expect(not os.path.exists(launcher_path), "C: stale rlc-monitored was not removed")
    checks.expect(session.real_rlc in read_bytes(os.path.join(build_b, "rlc-with-clang")).decode(),
                  "D: rlc-with-clang does not run the real compiler after disabling")
    attempt("B2 ON in the cache, no setting anywhere", fresh_build(), {},
            ["-DRLC_MONITOR_ENABLED=ON"], succeeds=False, message="are not both set")
    attempt("B4 only RLC_MONITOR_WRAPPER", fresh_build(), {"RLC_MONITOR_WRAPPER": WRAPPER},
            succeeds=False, message="Set both")
    attempt("B4 only RLC_MONITOR_LOG_DIR", fresh_build(), {"RLC_MONITOR_LOG_DIR": logs},
            succeeds=False, message="Set both")
    build_b5 = fresh_build()
    attempt("B5 no setting, nothing cached", build_b5, {}, message="RLC monitor: disabled")
    checks.expect("RLC_MONITOR_ENABLED" not in cache_of(build_b5),
                  "B5: RLC_MONITOR_ENABLED was written to the cache")
    attempt("B5 then B3 in the same build directory", build_b5, monitor,
            message="RLC monitor: enabled")
    attempt("B3 setting from -D and from the environment", fresh_build(),
            {"RLC_MONITOR_LOG_DIR": logs}, ["-DRLC_MONITOR_WRAPPER=" + WRAPPER],
            message="RLC monitor: enabled")
    attempt("B3 -D and environment disagree", fresh_build(), monitor,
            ["-DRLC_MONITOR_LOG_DIR=" + base], succeeds=False, message="in the CMake cache but")

    # Checks made when the monitor is enabled.
    attempt("enabled: wrapper missing", fresh_build(),
            {"RLC_MONITOR_WRAPPER": WRAPPER + ".missing", "RLC_MONITOR_LOG_DIR": logs},
            succeeds=False, message="wrapper not found")
    attempt("enabled: log directory missing", fresh_build(),
            {"RLC_MONITOR_WRAPPER": WRAPPER, "RLC_MONITOR_LOG_DIR": logs + "-missing"},
            succeeds=False, message="log directory not found")
    if os.geteuid() != 0:
        read_only = os.path.join(base, "read-only logs")
        os.mkdir(read_only)
        os.chmod(read_only, 0o555)
        try:
            attempt("enabled: log directory not writable", fresh_build(),
                    {"RLC_MONITOR_WRAPPER": WRAPPER, "RLC_MONITOR_LOG_DIR": read_only},
                    succeeds=False, message="not writable")
        finally:
            os.chmod(read_only, 0o755)
    else:
        say("    note: the read-only log directory check is not run as root")
    prefix_without_python = os.path.join(base, "prefix without python3")
    os.makedirs(os.path.join(prefix_without_python, "bin"))
    for name in os.listdir(os.path.join(session.prefix, "bin")):
        if name != "python3":
            os.symlink(os.path.join(session.prefix, "bin", name),
                       os.path.join(prefix_without_python, "bin", name))
    os.symlink(os.path.join(session.prefix, "lib"), os.path.join(prefix_without_python, "lib"))
    attempt("enabled: no python3 in the Conda bin directory", fresh_build(),
            dict(monitor, CONDA_PREFIX=prefix_without_python), succeeds=False,
            message="needs python3")
    leftovers = [name for name in os.listdir(logs) if name.startswith(".rlc_monitor")]
    checks.expect(not leftovers, "configuration probes left in the log directory: %r" % leftovers)
    checks.finish()


def shared_monitored_project(session):
    """Configure the monitored Kuhn Poker project (two traces) and run verify_all once."""
    if session.monitored is None:
        base = session.new_dir("monitored")
        project = make_project(session, os.path.join(base, "project"), traces=2)
        logs = make_logs(base)
        environment = monitored_environment(logs)
        build_dir = os.path.join(project, "build_cmake")
        state = {"base": base, "project": project, "logs": logs, "environment": environment,
                 "build": build_dir, "fallback": FallbackWatch()}
        state["configured"] = configure(session, project, build_dir, environment)
        state["built"] = None
        if state["configured"].returncode == 0:
            state["built"] = build(session, project, build_dir, environment, "verify_all")
        session.monitored = state
    state = session.monitored
    if state["configured"].returncode != 0:
        raise Failure("configuration failed:\n" + tail(state["configured"]))
    return state


def trace_of(metadata):
    for part in metadata.get("parent_cmdline") or []:
        if part.endswith(".trace.txt"):
            return os.path.basename(part)
    return None


def test_monitored_verify_all(session):
    """With the monitor enabled, verify_all passes and every call site is recorded completely."""
    checks = Checks()
    state = shared_monitored_project(session)
    project, logs, build_dir = state["project"], state["logs"], state["build"]
    checks.expect("RLC monitor: enabled" in output_text(state["configured"]),
                  "no 'RLC monitor: enabled' status line")
    checks.expect(state["built"].returncode == 0 and five_tests_passed(build_dir),
                  "verify_all did not pass 5/5:\n" + tail(state["built"]))
    records, problems = invocation_records(logs)
    checks.expect(not problems, "unreadable records: %r" % problems)
    snapshot_id = rlc_wrapper.read_project_sources(project)[0]
    sites = dict.fromkeys(run_experiment.CALL_SITES, 0)
    per_trace = {}
    for path, metadata in records:
        name = os.path.basename(path)
        checks.expect(metadata.get("status") == "success", "%s: status %r" % (name, metadata.get("status")))
        checks.expect(metadata.get("logging_complete") is True,
                      "%s: logging incomplete: %r" % (name, metadata.get("logging_errors")))
        checks.expect(metadata.get("experiment_id_issue") is None,
                      "%s: experiment_id_issue %r" % (name, metadata.get("experiment_id_issue")))
        checks.expect(metadata.get("project_snapshot_id") == snapshot_id,
                      "%s: unexpected project_snapshot_id" % name)
        site = run_experiment.classify_call_site(metadata)
        sites[site] += 1
        if site == "rlc_action":
            trace = trace_of(metadata)
            per_trace[trace] = per_trace.get(trace, 0) + 1
    traces = sorted(name for name in os.listdir(os.path.join(project, "traces"))
                    if name.endswith(".trace.txt"))
    say("    records by call site: %s" % run_experiment.format_counts(sites))
    checks.expect(sites["game_build"] == 1, "expected 1 game_build record, found %d" % sites["game_build"])
    checks.expect(sites["fuzzer_ir"] == 1, "expected 1 fuzzer_ir record, found %d" % sites["fuzzer_ir"])
    checks.expect(sites["rlc_test"] >= 1, "no rlc_test record")
    checks.expect(sites["other"] == 0, "%d record(s) of unknown call sites" % sites["other"])
    checks.expect(sorted(per_trace) == traces,
                  "rlc_action records by trace %r do not cover the traces %r" % (per_trace, traces))
    counts = set(per_trace.values())
    checks.expect(len(counts) == 1, "traces have different numbers of RLC calls: %r" % per_trace)
    if len(counts) == 1:
        calls_per_trace = counts.pop()
        expected = 2 + sites["rlc_test"] + len(traces) * calls_per_trace
        say("    rlc-test calls RLC %d time(s); rlc-action calls RLC %d time(s) per trace"
            % (sites["rlc_test"], calls_per_trace))
        say("    expected RLC calls per verify_all from a clean build directory: "
            "1 game_build + 1 fuzzer_ir + %d rlc_test + %d x N traces = %d for N = %d"
            % (sites["rlc_test"], calls_per_trace, expected, len(traces)))
        checks.expect(len(records) == expected,
                      "found %d records, expected %d" % (len(records), expected))
    unassigned, _ = run_experiment.list_invocation_records(
        os.path.join(logs, rlc_wrapper.UNASSIGNED_DIR_NAME))
    checks.expect(not unassigned, "%d unassigned record(s)" % len(unassigned))
    primary, _, _ = run_experiment.read_error_log_entries(
        os.path.join(logs, rlc_wrapper.PRIMARY_ERROR_LOG_NAME), 0)
    checks.expect(not primary, "primary error log entries: %r" % primary[:3])
    related = state["fallback"].related(project)
    checks.expect(not related, "fallback error log entries: %r" % related[:3])
    checks.finish()


def test_manual_tools(session):
    """rlc-action and rlc-random run by hand with --rlc build_cmake/rlc-with-clang are recorded."""
    checks = Checks()
    state = shared_monitored_project(session)
    project, logs, build_dir = state["project"], state["logs"], state["build"]
    checks.require(state["built"] is not None, "the shared project was not built")
    stdlib = cache_of(build_dir)["RLC_STDLIB"]
    driver = os.path.join(build_dir, "rlc-with-clang")
    commands = (
        ("rlc_action", [session.tool("rlc-action"), "game.rl", "traces/game1.trace.txt",
                        "--rlc", driver, "--stdlib", stdlib]),
        ("rlc_random", [session.tool("rlc-random"), "game.rl", "--rlc", driver, "--stdlib", stdlib]),
    )
    for site, command in commands:
        before = {path for path, _ in invocation_records(logs)[0]}
        completed = run(command, state["environment"], cwd=project, timeout=1200)
        checks.expect(completed.returncode == 0, "%s exited with %d:\n%s"
                      % (os.path.basename(command[0]), completed.returncode, tail(completed)))
        new = [(path, metadata) for path, metadata in invocation_records(logs)[0]
               if path not in before]
        sites = [run_experiment.classify_call_site(metadata) for _, metadata in new]
        checks.expect(new and all(found == site for found in sites),
                      "%s: new records have call sites %r" % (site, sites))
        checks.expect(all(metadata.get("logging_complete") is True for _, metadata in new),
                      "%s: a new record is incomplete" % site)
        say("    %s: exit %d, %d new record(s)" % (site, completed.returncode, len(new)))
        if site == "rlc_action":
            expected = read_bytes(os.path.join(project, "traces", "game1.expected.txt")).decode().strip()
            lines = [line.strip() for line in completed.stdout.decode().splitlines() if line.strip()]
            checks.expect(lines and lines[-1] == expected,
                          "rlc-action did not reach the expected final state")
    checks.finish()


def test_broken_source(session):
    """A broken game.rl: the failure is recorded completely and its snapshot reproduces it."""
    checks = Checks()
    base = session.new_dir("broken")
    project = make_project(session, os.path.join(base, "project"))
    logs = make_logs(base)
    environment = monitored_environment(logs)
    build_dir = os.path.join(project, "build_cmake")
    configured = configure(session, project, build_dir, environment)
    checks.require(configured.returncode == 0, "configuration failed:\n" + tail(configured))
    append_bytes(os.path.join(project, "game.rl"), BROKEN_SOURCE)
    built = build(session, project, build_dir, environment)
    checks.expect(built.returncode != 0, "the build of a broken game.rl succeeded")
    records, _ = invocation_records(logs)
    failed = [(path, metadata) for path, metadata in records if metadata.get("status") == "failed"]
    checks.require(failed, "no failed record; statuses: %r"
                   % [metadata.get("status") for _, metadata in records])
    for path, metadata in failed:
        name = "%s (%s)" % (os.path.basename(path), run_experiment.classify_call_site(metadata))
        stderr_data = read_bytes(os.path.join(path, "stderr.txt"))
        checks.expect(stderr_data and metadata.get("stderr_size_bytes") == len(stderr_data)
                      and metadata.get("stderr_sha256") == hashlib.sha256(stderr_data).hexdigest(),
                      "%s: stderr.txt is empty or does not match its size and hash" % name)
        checks.expect(metadata.get("logging_complete") is True, "%s: logging incomplete" % name)
        # The recorded stderr is complete: calling the compiler directly gives the same bytes.
        direct = run([session.real_rlc] + metadata["arguments"], environment,
                     cwd=metadata["cwd"], timeout=1200)
        checks.expect(direct.returncode == metadata.get("exit_code") and direct.stderr == stderr_data,
                      "%s: a direct call gives exit %d and %d stderr bytes, the record %r and %d"
                      % (name, direct.returncode, len(direct.stderr), metadata.get("exit_code"),
                         len(stderr_data)))
        # The project snapshot reproduces the error with the real compiler.
        reproduction = os.path.join(base, "reproduce-" + os.path.basename(path))
        shutil.copytree(os.path.join(logs, EXPERIMENT_ID, "snapshots", "project",
                                     metadata["project_snapshot_id"]), reproduction)
        arguments = [replace_prefix(argument, project, reproduction)
                     for argument in metadata["arguments"]]
        if "-o" in arguments:
            arguments[arguments.index("-o") + 1] = os.path.join(reproduction, "output")
        reproduced = run([session.real_rlc] + arguments, clean_environment(), cwd=reproduction,
                         timeout=1200)
        normalised = reproduced.stderr.replace(reproduction.encode(), project.encode())
        checks.expect(reproduced.returncode == metadata.get("exit_code") and normalised == stderr_data,
                      "%s: the snapshot gives exit %d and a different error:\n%s"
                      % (name, reproduced.returncode, reproduced.stderr.decode("utf-8", "replace")[-1500:]))
        say("    %s: exit %s, %d stderr bytes, reproduced from snapshot %s"
            % (name, metadata.get("exit_code"), len(stderr_data), metadata["project_snapshot_id"][:12]))
    checks.finish()


def wait_for_running_record(experiment_dir, process, timeout=900):
    """Return the path of the first record seen with status "running", or None."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        for name in sorted(os.listdir(experiment_dir)):
            if not name.startswith("invocation_"):
                continue
            try:
                with open(os.path.join(experiment_dir, name, "metadata.json"), "rb") as handle:
                    metadata = json.loads(handle.read().decode())
            except (OSError, ValueError):
                continue
            if metadata.get("status") == "running":
                return os.path.join(experiment_dir, name)
        time.sleep(0.02)
    return None


def test_interrupted_build(session):
    """SIGINT or SIGTERM to the build's process group: records end signaled or running, no rlc left."""
    checks = Checks()
    for signal_name in ("SIGINT", "SIGTERM"):
        number = getattr(signal, signal_name)
        outcome = None
        for attempt_number in range(1, 4):
            base = session.new_dir("interrupt-%s-%d" % (signal_name, attempt_number))
            project = make_project(session, os.path.join(base, "project"))
            logs = make_logs(base)
            environment = monitored_environment(logs)
            build_dir = os.path.join(project, "build_cmake")
            configured = configure(session, project, build_dir, environment)
            checks.require(configured.returncode == 0, "configuration failed:\n" + tail(configured))
            with open(os.path.join(base, "build.log"), "wb") as log:
                process = subprocess.Popen(
                    [session.cmake, "--build", build_dir, "--target", "verify_all"],
                    env=environment, cwd=project, stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True)
                try:
                    running = wait_for_running_record(os.path.join(logs, EXPERIMENT_ID), process)
                    if running is not None:
                        os.killpg(process.pid, number)
                    process.wait(timeout=600)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
            lingering = wait_until_gone(project)
            checks.expect(not lingering, "%s: processes still running after the build ended: %r"
                          % (signal_name, lingering))
            if running is None:
                say("    %s attempt %d: no compiler call was caught running; retrying"
                    % (signal_name, attempt_number))
                continue
            with open(os.path.join(running, "metadata.json"), "rb") as handle:
                metadata = json.loads(handle.read().decode())
            status = metadata.get("status")
            statuses = [m.get("status") for _, m in invocation_records(logs)[0]]
            say("    %s attempt %d: build exit %d; interrupted call (%s) ended %s%s; all statuses %r"
                % (signal_name, attempt_number, process.returncode,
                   run_experiment.classify_call_site(metadata), status,
                   " (%s)" % metadata.get("signal") if status == "signaled" else "", statuses))
            checks.expect(all(s in ("success", "signaled", "running") for s in statuses),
                          "%s: unexpected statuses %r" % (signal_name, statuses))
            if status in ("signaled", "running"):
                outcome = status
                break
            say("    %s attempt %d: the call finished before the signal; retrying"
                % (signal_name, attempt_number))
        checks.expect(outcome is not None,
                      "%s: no attempt interrupted a running compiler call" % signal_name)
    checks.finish()


def test_unwritable_log_dir_during_build(session):
    """An unwritable log directory does not change the build; the fallback log has entries; check fails."""
    checks = Checks()
    base = session.new_dir("unwritable")
    nsr = make_nsr(session, os.path.join(base, "nsr"))
    logs = os.path.join(base, "logs")
    workspaces = os.path.join(base, "workspaces")
    os.mkdir(logs)
    rules = os.path.join(base, "rules.txt")
    write_bytes(rules, b"Kuhn Poker rules (integration test placeholder)\n")
    started = launcher("start", "--nsr", nsr, "--game", "kuhn_poker", "--agent", "integration-test",
                       "--rules", rules, "--workspace-root", workspaces, "--log-dir", logs)
    checks.require(started.returncode == 0, "start failed:\n" + tail(started))
    exports = parse_exports(started.stdout.decode())
    experiment_id = exports["EXPERIMENT_ID"]
    workspace = os.path.join(workspaces, experiment_id)
    run_experiment.assemble_example_project(nsr, workspace)
    environment = clean_environment()
    environment.update(exports)
    build_dir = os.path.join(workspace, "build_cmake")
    configured = configure(session, workspace, build_dir, environment)
    checks.require(configured.returncode == 0, "configuration failed:\n" + tail(configured))
    fallback = FallbackWatch()
    with unwritable_directory(logs) as how:
        say("    log directory %s during the build" % how)
        built = build(session, workspace, build_dir, environment)
    checks.expect(built.returncode == 0, "the build failed:\n" + tail(built))
    for relative in (os.path.join("result", "game"), os.path.join("result", "game_fuzzer"),
                     os.path.join("temp", "fuzzer", "game.raw.ll")):
        path = os.path.join(build_dir, relative)
        checks.expect(os.path.isfile(path) and os.path.getsize(path) > 0,
                      "%s is missing or empty" % relative)
    related = fallback.related(workspace)
    checks.expect(related, "no fallback error log entry for the workspace")
    if related:
        say("    %d fallback error log entr%s, first: %s"
            % (len(related), "y" if len(related) == 1 else "ies", related[0]["message"]))
    checked = launcher("check", experiment_id, "--log-dir", logs, "--workspace-root", workspaces)
    report = checked.stdout.decode()
    checks.expect(checked.returncode == 1 and "the fallback error log" in report,
                  "check did not fail because of the fallback error log:\n" + report)
    checks.finish()


def test_preflight(session):
    """preflight passes without --rlc and with --rlc to the same compiler; fails for a missing one."""
    checks = Checks()
    base = session.new_dir("preflight")
    nsr = make_nsr(session, os.path.join(base, "nsr"))
    logs = os.path.join(base, "logs")
    os.mkdir(logs)

    def tree_digest(root):
        digest = hashlib.sha256()
        for directory, _, files in sorted(os.walk(root)):
            for name in sorted(files):
                path = os.path.join(directory, name)
                digest.update(os.path.relpath(path, root).encode() + b"\0" + read_bytes(path))
        return digest.hexdigest()

    nsr_before = tree_digest(nsr)
    alternative = os.path.join(base, "alternative bin")
    os.mkdir(alternative)
    os.symlink(session.real_rlc, os.path.join(alternative, "rlc"))
    cases = (
        ("without --rlc", [], 0),
        ("with --rlc to the same compiler", ["--rlc", os.path.join(alternative, "rlc")], 0),
        ("with --rlc to a missing path", ["--rlc", os.path.join(base, "missing", "rlc")], 1),
    )
    for description, arguments, expected in cases:
        completed = launcher("preflight", "--nsr", nsr, "--log-dir", logs, *arguments)
        checks.expect(completed.returncode == expected, "preflight %s: exit %d, expected %d:\n%s"
                      % (description, completed.returncode, expected, tail(completed)))
        say("    preflight %s: exit %d" % (description, completed.returncode))
    checks.expect(os.listdir(logs) == [], "preflight wrote to the log directory: %r" % os.listdir(logs))
    checks.expect(tree_digest(nsr) == nsr_before, "preflight changed the NSR")
    checks.finish()


def test_end_to_end(session):
    """start, then configure and verify_all with the printed environment, then check passes."""
    checks = Checks()
    base = session.new_dir("end-to-end")
    nsr = make_nsr(session, os.path.join(base, "nsr"))
    logs = os.path.join(base, "logs")
    workspaces = os.path.join(base, "workspaces")
    os.mkdir(logs)
    rules = os.path.join(base, "rules.txt")
    write_bytes(rules, b"Kuhn Poker rules (integration test placeholder)\n")
    started = launcher("start", "--nsr", nsr, "--game", "kuhn_poker", "--agent", "integration-test",
                       "--rules", rules, "--workspace-root", workspaces, "--log-dir", logs)
    checks.require(started.returncode == 0, "start failed:\n" + tail(started))
    exports = parse_exports(started.stdout.decode())
    checks.require(set(exports) >= {"EXPERIMENT_ID", "RLC_MONITOR_WRAPPER", "RLC_MONITOR_LOG_DIR"},
                   "start printed %r" % exports)
    experiment_id = exports["EXPERIMENT_ID"]
    say("    start: %s; printed %s" % (experiment_id, ", ".join(sorted(exports))))
    workspace = os.path.join(workspaces, experiment_id)
    run_experiment.assemble_example_project(nsr, workspace)
    environment = clean_environment()
    environment.update(exports)
    build_dir = os.path.join(workspace, "build_cmake")
    configured = configure(session, workspace, build_dir, environment)
    checks.require(configured.returncode == 0, "configuration failed:\n" + tail(configured))
    built = build(session, workspace, build_dir, environment, "verify_all")
    checks.expect(built.returncode == 0 and five_tests_passed(build_dir),
                  "verify_all did not pass 5/5:\n" + tail(built))
    checked = launcher("check", experiment_id, "--log-dir", logs, "--workspace-root", workspaces)
    report = checked.stdout.decode()
    for line in report.splitlines():
        say("    | " + line)
    checks.expect(checked.returncode == 0 and ": PASS" in report, "check did not pass")
    checks.finish()


def test_tool_arguments(session):
    """Show the arguments and working directory that rlc-test and rlc-action pass to RLC."""
    checks = Checks()
    state = shared_monitored_project(session)
    project, logs, build_dir = state["project"], state["logs"], state["build"]
    stdlib = os.path.realpath(cache_of(build_dir)["RLC_STDLIB"])
    project_files = {os.path.realpath(os.path.join(project, name))
                     for name in os.listdir(project) if name.endswith(".rl")}
    shown = dict.fromkeys(("rlc_test", "rlc_action"), 0)
    for path, metadata in invocation_records(logs)[0]:
        site = run_experiment.classify_call_site(metadata)
        if site not in shown:
            continue
        shown[site] += 1
        name = os.path.basename(path)
        say("    %s %s" % (site, name))
        say("      parent:    %s" % shlex.join(metadata.get("parent_cmdline") or ["(unknown)"]))
        say("      cwd:       %s" % metadata.get("cwd"))
        say("      arguments: %s" % shlex.join(metadata.get("arguments") or []))
        say("      extra inputs: %s" % json.dumps(metadata.get("extra_inputs")))
        say("      include dirs outside the project: %s"
            % json.dumps(metadata.get("include_dirs_outside_project")))
        inputs, _ = rlc_wrapper.classify_arguments(metadata.get("arguments") or [])
        saved = {entry["original_path"] for entry in metadata.get("extra_inputs") or []
                 if entry.get("sha256")}
        for argument in inputs:
            resolved = rlc_wrapper.resolve_path(metadata.get("cwd"), argument)
            checks.expect(os.path.realpath(resolved) in project_files or resolved in saved,
                          "%s: input %s is neither in the project snapshot nor saved" % (name, argument))
        for directory in metadata.get("include_dirs_outside_project") or []:
            checks.expect(os.path.realpath(directory) == stdlib,
                          "%s: include directory outside the project other than the stdlib: %s"
                          % (name, directory))
    checks.expect(shown["rlc_test"] and shown["rlc_action"],
                  "records found for rlc-test and rlc-action: %r" % shown)
    checks.finish()


TESTS = (
    (1, "transparency against the real compiler", test_transparency),
    (2, "disabled monitor leaves the build unchanged", test_disabled_monitor_leaves_build_unchanged),
    (3, "configuration rules", test_configuration_rules),
    (4, "monitored verify_all", test_monitored_verify_all),
    (5, "rlc-action and rlc-random run by hand", test_manual_tools),
    (6, "broken game.rl", test_broken_source),
    (7, "interrupted build", test_interrupted_build),
    (8, "unwritable log directory during a build", test_unwritable_log_dir_during_build),
    (9, "preflight", test_preflight),
    (10, "end to end: start, verify_all, check", test_end_to_end),
    (11, "arguments of rlc-test and rlc-action", test_tool_arguments),
)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def skip_reason():
    system, machine = platform.system(), platform.machine()
    if system != "Linux" or machine not in ("x86_64", "amd64", "AMD64"):
        return "the integration tests need native Linux x86_64; this is %s/%s" % (system, machine)
    if not os.environ.get("CONDA_PREFIX"):
        return "activate the Conda environment created from environment.yml first (CONDA_PREFIX is not set)"
    return None


def environment_problems():
    prefix = os.environ["CONDA_PREFIX"]
    problems = []
    for tool in ("rlc", "rlc-test", "rlc-action", "rlc-random"):
        if not run_experiment.is_executable_file(os.path.join(prefix, "bin", tool)):
            problems.append("%s is missing from %s/bin" % (tool, prefix))
    for tool in ("cmake", "ninja"):
        if shutil.which(tool) is None:
            problems.append("%s is not on PATH" % tool)
    return problems


def nsr_input_problems(nsr_dir):
    """Check the external NSR and the original regression fixture before running tests."""
    problems = []
    if not os.path.isdir(nsr_dir):
        problems.append("current NSR directory not found: %s (use --nsr or RULEBOOK_NSR_DIR)"
                        % nsr_dir)
    else:
        for name in ("CMakeLists.txt", "AGENTS.md"):
            path = os.path.join(nsr_dir, name)
            if not os.path.isfile(path) or not os.access(path, os.R_OK):
                problems.append("current NSR file missing or unreadable: %s" % path)
    if not os.path.isdir(FIXTURE_NSR):
        problems.append("original test fixture directory not found: %s" % FIXTURE_NSR)
    else:
        path = os.path.join(FIXTURE_NSR, "CMakeLists.txt")
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            problems.append("original test fixture file missing or unreadable: %s" % path)
    return problems


def restore_fallback_log(path, existed, start, owned_root):
    """Remove this run's fallback log entries if nothing else was appended meanwhile."""
    try:
        entries, unparseable, truncated = run_experiment.read_error_log_entries(path, start)
    except OSError:
        return
    if unparseable or truncated or not os.path.exists(path):
        return
    if all(entry.get("project_root")
           and run_experiment.path_within(entry["project_root"], owned_root) for entry in entries):
        if existed:
            os.truncate(path, start)
        else:
            os.unlink(path)


def remove_tree(path):
    for directory, subdirectories, _ in os.walk(path):
        for name in subdirectories:
            target = os.path.join(directory, name)
            if not os.path.islink(target):
                os.chmod(target, 0o755)
    shutil.rmtree(path, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="RLC monitor integration tests (Linux x86_64).")
    parser.add_argument("--only", type=int, nargs="+", metavar="N", help="run only these tests")
    parser.add_argument("--keep", action="store_true", help="keep the temporary directory")
    parser.add_argument("--nsr", metavar="PATH",
                        help="current Non-Specific Repository directory "
                             "(overrides RULEBOOK_NSR_DIR and the default sibling path)")
    arguments = parser.parse_args(argv)
    nsr_dir = os.path.realpath(os.path.expanduser(
        arguments.nsr or os.environ.get("RULEBOOK_NSR_DIR") or DEFAULT_NSR_DIR))

    reason = skip_reason()
    if reason:
        say("SKIPPED: %s." % reason)
        return SKIP_STATUS
    problems = environment_problems() + nsr_input_problems(nsr_dir)
    if problems:
        for problem in problems:
            say("ERROR: %s" % problem)
        return 1

    root = tempfile.mkdtemp(prefix="rlc_monitor_integration_")
    session = Session(root, nsr_dir)
    fallback_path = rlc_wrapper.fallback_error_log_path()
    fallback_existed = os.path.exists(fallback_path)
    fallback_start = run_experiment.file_size(fallback_path)
    version = " ".join(run([session.real_rlc, "--version"]).stdout.decode("utf-8", "replace").split())
    say("RLC monitor integration tests")
    say("  CONDA_PREFIX: %s" % session.prefix)
    say("  Python:       %s (%s)" % (sys.executable, platform.python_version()))
    say("  CMake:        %s" % run([session.cmake, "--version"]).stdout.decode().splitlines()[0])
    say("  RLC:          %s (%s)" % (session.real_rlc, version[:120] or "?"))
    say("  user id:      %d%s" % (os.geteuid(), " (root)" if os.geteuid() == 0 else ""))
    say("  NSR:          %s" % session.nsr_dir)
    say("  fixture:      %s" % FIXTURE_NSR)
    say("  temporary:    %s" % root)

    results = []
    for number, name, function in TESTS:
        if arguments.only and number not in arguments.only:
            continue
        title = "%d %s" % (number, name)
        say("\n[ RUN  ] %s" % title)
        started = time.monotonic()
        try:
            function(session)
            status, detail = "PASS", ""
        except Failure as failure:
            status, detail = "FAIL", str(failure)
        except Exception:
            status, detail = "FAIL", traceback.format_exc()
        say("[ %s ] %s (%.0f s)" % (status, title, time.monotonic() - started))
        for line in detail.splitlines():
            say("    ! " + line)
        results.append((title, status))

    restore_fallback_log(fallback_path, fallback_existed, fallback_start, root)
    if arguments.keep:
        say("\nTemporary files kept in %s" % root)
    else:
        remove_tree(root)
    say("\nSummary:")
    for title, status in results:
        say("  %-4s %s" % (status, title))
    counts = {status: sum(1 for _, s in results if s == status) for status in ("PASS", "FAIL")}
    say("%d passed, %d failed, %d skipped" % (counts["PASS"], counts["FAIL"],
                                             len(TESTS) - len(results)))
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
