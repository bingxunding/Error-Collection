#!/usr/bin/env python3
"""Launcher and health check for RLC monitoring experiments.

    python3 run_experiment.py preflight --nsr PATH --log-dir DIR [--rlc PATH]
    python3 run_experiment.py start --nsr PATH --game NAME --agent NAME --rules PDF \\
        --workspace-root DIR --log-dir DIR [--rlc PATH] [--exec "COMMAND"]
    python3 run_experiment.py check EXPERIMENT_ID --log-dir DIR --workspace-root DIR

Every subcommand requires an activated Conda environment (CONDA_PREFIX). The
monitoring wrapper is always rlc_wrapper.py next to this file. The real
compiler is --rlc when given, else $CONDA_PREFIX/bin/rlc, which is what the
NSR CMakeLists.txt finds by default. Compilers are compared by real path.

Exit status: 0 on success (check: PASS), 1 on failure (check: FAIL), 2 for
usage or environment errors. With --exec, start exits with the command's status.

See README.md for details.
"""

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile

import rlc_wrapper

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPER = os.path.join(HERE, "rlc_wrapper.py")

SUCCESS_STATUS = 0
FAILURE_STATUS = 1
USAGE_STATUS = 2

PREFLIGHT_EXPERIMENT_ID = "experiment_0"
EXPERIMENT_DIR_PATTERN = re.compile(r"experiment_([0-9]+)")
BUILD_FILES = ("CMakeLists.txt", os.path.join("cmake", "rulebook_game.cmake"), "environment.yml")
STATUSES = ("success", "failed", "signaled", "running", "wrapper_error")
CALL_SITES = ("game_build", "fuzzer_ir", "rlc_test", "rlc_action", "rlc_random", "other")
CMAKE_TRUE_VALUES = ("1", "ON", "YES", "TRUE", "Y")


class LauncherError(Exception):
    """A problem that stops a subcommand; the message is shown to the user."""


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def utc_now_text():
    return rlc_wrapper.format_utc(rlc_wrapper.utc_now())


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def load_json(path):
    with open(path, "rb") as handle:
        return json.loads(handle.read().decode("utf-8"))


def same_path(first, second):
    return os.path.realpath(first) == os.path.realpath(second)


def path_within(path, root):
    return rlc_wrapper.is_within(os.path.realpath(path), os.path.realpath(root))


def conda_prefix():
    prefix = os.environ.get("CONDA_PREFIX")
    if not prefix:
        raise LauncherError(
            "CONDA_PREFIX is not set: activate the Conda environment with the Rulebook tools first")
    return prefix


def select_real_compiler(requested, prefix):
    """--rlc when given, else the compiler that CMake finds by default."""
    if requested:
        return os.path.abspath(requested)
    return os.path.join(prefix, "bin", "rlc")


def is_executable_file(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def check_writable_directory(path):
    if not os.path.isdir(path):
        raise LauncherError("log directory does not exist: %s" % path)
    try:
        descriptor, probe = tempfile.mkstemp(prefix=".rlc_monitor_probe_", dir=path)
        os.close(descriptor)
        os.unlink(probe)
    except OSError as error:
        raise LauncherError("log directory is not writable: %s (%s)" % (path, error))


def read_cmake_cache(path):
    """Return {name: value} for the NAME:TYPE=VALUE entries of a CMakeCache.txt."""
    entries = {}
    with open(path, encoding="utf-8", errors="surrogateescape") as handle:
        for line in handle:
            line = line.rstrip("\r\n")
            if not line or line.startswith(("#", "//")):
                continue
            key, separator, value = line.partition("=")
            if separator:
                entries[key.partition(":")[0]] = value
    return entries


def cmake_true(value):
    return value is not None and value.strip().upper() in CMAKE_TRUE_VALUES


def monitor_variables(log_dir, experiment_id, real_rlc_if_requested):
    """Environment variables that enable the monitor for an agent or a preflight build."""
    variables = {
        "EXPERIMENT_ID": experiment_id,
        "RLC_MONITOR_WRAPPER": WRAPPER,
        "RLC_MONITOR_LOG_DIR": log_dir,
    }
    if real_rlc_if_requested is not None:
        variables["RULEBOOK_RLC"] = real_rlc_if_requested
    return variables


def child_environment(variables):
    """The current environment plus variables. Without --rlc, an inherited
    RULEBOOK_RLC is dropped, so that CMake finds the same compiler as recorded."""
    environment = dict(os.environ)
    if "RULEBOOK_RLC" not in variables:
        environment.pop("RULEBOOK_RLC", None)
    environment.update(variables)
    return environment


def run_captured(command, environment, cwd):
    """Run a command; return (returncode, combined stdout and stderr as text)."""
    completed = subprocess.run(
        command, env=environment, cwd=cwd,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return completed.returncode, completed.stdout.decode("utf-8", "replace")


def tail(text, lines=40):
    return "\n".join(text.splitlines()[-lines:])


def assemble_example_project(nsr_dir, project_dir):
    """Assemble the Kuhn Poker example with the NSR build files into project_dir.

    The example's trace "gameN.txt" is renamed to "gameN.trace.txt", the only
    name that the CMake trace helper recognises.
    """
    example = os.path.join(nsr_dir, "examples", "kuhn_poker")
    os.makedirs(os.path.join(project_dir, "cmake"), exist_ok=True)
    os.makedirs(os.path.join(project_dir, "traces"), exist_ok=True)
    for name in sorted(os.listdir(example)):
        if name.endswith(".rl"):
            shutil.copyfile(os.path.join(example, name), os.path.join(project_dir, name))
    traces = os.path.join(example, "traces")
    for name in sorted(os.listdir(traces)):
        if name.startswith(".") or not os.path.isfile(os.path.join(traces, name)):
            continue
        if name.endswith((".expected.txt", ".trace.txt")):
            target = name
        elif name.endswith(".txt"):
            target = name[:-len(".txt")] + ".trace.txt"
        else:
            continue
        shutil.copyfile(os.path.join(traces, name), os.path.join(project_dir, "traces", target))
    for relative in BUILD_FILES:
        shutil.copyfile(os.path.join(nsr_dir, relative), os.path.join(project_dir, relative))


def list_invocation_records(directory):
    """Return (records, problems) for the invocation_* directories in directory.

    records is a list of (directory name, metadata dict); problems describes
    invocation directories whose metadata.json is missing or unreadable.
    """
    records = []
    problems = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return records, problems
    for name in names:
        path = os.path.join(directory, name)
        if not name.startswith("invocation_") or not os.path.isdir(path):
            continue
        try:
            metadata = load_json(os.path.join(path, "metadata.json"))
        except (OSError, ValueError) as error:
            problems.append("%s: metadata.json is missing or unreadable (%s)" % (name, error))
            continue
        if not isinstance(metadata, dict):
            problems.append("%s: metadata.json is not a JSON object" % name)
            continue
        records.append((name, metadata))
    return records, problems


def read_error_log_entries(path, start):
    """Return (entries after offset start, unparseable line count, truncated flag).

    If the log is smaller than start, it was truncated or replaced, and it is
    read from the beginning.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], 0, False
    truncated = size < start
    if truncated:
        start = 0
    with open(path, "rb") as handle:
        handle.seek(start)
        data = handle.read()
    entries = []
    unparseable = 0
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line.decode("utf-8"))
        except ValueError:
            unparseable += 1
            continue
        if isinstance(entry, dict):
            entries.append(entry)
        else:
            unparseable += 1
    return entries, unparseable, truncated


def classify_call_site(metadata):
    """Name the call site of an invocation from its parent command line and arguments."""
    parent = metadata.get("parent_cmdline") or []
    parent_names = [os.path.basename(str(part)) for part in parent[:3]]
    for tool, site in (("rlc-test", "rlc_test"), ("rlc-action", "rlc_action"),
                       ("rlc-random", "rlc_random")):
        if tool in parent_names:
            return site
    arguments = [str(argument) for argument in metadata.get("arguments") or []]
    if "--fuzzer" in arguments and "--ir" in arguments:
        return "fuzzer_ir"
    if "-o" in arguments and any(os.path.basename(a) == "game_main.rl" for a in arguments):
        return "game_build"
    return "other"


def format_counts(counts):
    return ", ".join("%s %d" % (name, count) for name, count in counts.items() if count) or "none"


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------

def preflight(nsr_dir, log_dir, requested_rlc, out):
    """Check end to end that monitoring works; return True on success.

    The check builds the NSR's Kuhn Poker example in a temporary project with
    a temporary log directory. Nothing is written to the NSR or to log_dir.
    """
    def say(message):
        print("[preflight] %s" % message, file=out)
        out.flush()

    prefix = conda_prefix()
    nsr_dir = os.path.abspath(nsr_dir)
    log_dir = os.path.abspath(log_dir)
    real_rlc = select_real_compiler(requested_rlc, prefix)
    failures = []

    try:
        check_writable_directory(log_dir)
    except LauncherError as error:
        failures.append(str(error))
    if not is_executable_file(real_rlc):
        failures.append("the real compiler does not exist or is not executable: %s" % real_rlc)
    for relative in BUILD_FILES + (os.path.join("examples", "kuhn_poker"),):
        if not os.path.exists(os.path.join(nsr_dir, relative)):
            failures.append("the NSR lacks %s: %s" % (relative, nsr_dir))
    if failures:
        for failure in failures:
            say("FAIL: %s" % failure)
        return False
    say("log directory %s is writable" % log_dir)

    temporary_root = tempfile.mkdtemp(prefix="rlc_monitor_preflight_")
    try:
        failures = run_preflight_build(
            nsr_dir, temporary_root, real_rlc, requested_rlc is not None, say)
    finally:
        shutil.rmtree(temporary_root, ignore_errors=True)
    if failures:
        for failure in failures:
            say("FAIL: %s" % failure)
        return False
    say("PASS (real compiler %s)" % os.path.realpath(real_rlc))
    return True


def run_preflight_build(nsr_dir, temporary_root, real_rlc, rlc_requested, say):
    """Configure and build game_build with monitoring; return a list of failures."""
    logs = os.path.join(temporary_root, "logs")
    experiment_dir = os.path.join(logs, PREFLIGHT_EXPERIMENT_ID)
    os.makedirs(experiment_dir)
    rlc_wrapper.write_json_atomic(
        os.path.join(experiment_dir, "experiment.json"),
        {"experiment_id": PREFLIGHT_EXPERIMENT_ID, "preflight": True,
         "created_at": utc_now_text()})
    fallback_log = rlc_wrapper.fallback_error_log_path()
    fallback_start = file_size(fallback_log)

    project = os.path.join(temporary_root, "project")
    assemble_example_project(nsr_dir, project)
    build = os.path.join(project, "build_cmake")
    variables = monitor_variables(
        logs, PREFLIGHT_EXPERIMENT_ID, real_rlc if rlc_requested else None)
    environment = child_environment(variables)
    cmake = shutil.which("cmake", path=environment.get("PATH"))
    if cmake is None:
        return ["cmake was not found on PATH"]

    say("configuring the Kuhn Poker example in %s" % project)
    status, output = run_captured(
        [cmake, "-S", project, "-B", build, "-G", "Ninja"], environment, project)
    if status != 0:
        return ["CMake configuration failed (exit status %d):\n%s" % (status, tail(output))]
    failures = []
    if "RLC monitor: enabled" not in output:
        failures.append("CMake did not report 'RLC monitor: enabled':\n%s" % tail(output))
    cache = read_cmake_cache(os.path.join(build, "CMakeCache.txt"))
    if not cmake_true(cache.get("RLC_MONITOR_ENABLED")):
        failures.append("CMakeCache.txt does not contain RLC_MONITOR_ENABLED=ON")
    cached_rlc = cache.get("RLC")
    if not cached_rlc or not same_path(cached_rlc, real_rlc):
        failures.append("CMake uses RLC=%s, not the real compiler %s"
                        % (cached_rlc, os.path.realpath(real_rlc)))
    if failures:
        return failures

    say("building game_build")
    status, output = run_captured(
        [cmake, "--build", build, "--target", "game_build"], environment, project)
    if status != 0:
        return ["building game_build failed (exit status %d):\n%s" % (status, tail(output))]

    records, problems = list_invocation_records(experiment_dir)
    failures.extend(problems)
    if len(records) != 1:
        failures.append("expected exactly one invocation record, found %d" % len(records))
    for name, metadata in records:
        if metadata.get("status") != "success":
            failures.append("%s: status is %r, not 'success'" % (name, metadata.get("status")))
        if metadata.get("logging_complete") is not True:
            failures.append("%s: logging is incomplete: %s" % (name, metadata.get("logging_errors")))
        if not metadata.get("project_snapshot_id"):
            failures.append("%s: project_snapshot_id is empty" % name)
        if metadata.get("experiment_id_issue") is not None:
            failures.append("%s: experiment_id_issue is %r"
                            % (name, metadata.get("experiment_id_issue")))

    primary_entries, _, _ = read_error_log_entries(
        os.path.join(logs, rlc_wrapper.PRIMARY_ERROR_LOG_NAME), 0)
    if primary_entries:
        failures.append("the temporary primary error log has entries, first: %s"
                        % json.dumps(primary_entries[0]))
    fallback_entries, _, _ = read_error_log_entries(fallback_log, fallback_start)
    related = [entry for entry in fallback_entries
               if entry.get("project_root") and path_within(entry["project_root"], temporary_root)]
    if related:
        failures.append("the fallback error log %s has entries for the preflight project, first: %s"
                        % (fallback_log, json.dumps(related[0])))
    return failures


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------

def allocate_experiment_id(log_dir):
    """Create the next experiment_NNN directory exclusively and return its name."""
    for _ in range(1000):
        numbers = []
        for name in os.listdir(log_dir):
            match = EXPERIMENT_DIR_PATTERN.fullmatch(name)
            if match:
                numbers.append(int(match.group(1)))
        experiment_id = "experiment_%03d" % (max(numbers, default=0) + 1)
        try:
            os.mkdir(os.path.join(log_dir, experiment_id))
        except FileExistsError:
            continue
        return experiment_id
    raise LauncherError("could not allocate an experiment directory in %s" % log_dir)


def compiler_description(path):
    info = {
        "path": path,
        "realpath": os.path.realpath(path),
        "sha256": None,
        "version_output": None,
        "version_error": None,
    }
    try:
        info["sha256"] = sha256_file(info["realpath"])
    except OSError as error:
        info["version_error"] = "cannot hash the compiler: %s" % error
    try:
        completed = subprocess.run(
            [path, "--version"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    except (OSError, subprocess.SubprocessError) as error:
        info["version_error"] = "cannot run %s --version: %s" % (path, error)
    else:
        info["version_output"] = completed.stdout.decode("utf-8", "replace")
        if completed.returncode != 0:
            info["version_error"] = "--version exited with status %d" % completed.returncode
    return info


def rl_language_core_description():
    description = {"version": None, "error": None, "python": sys.executable}
    try:
        description["version"] = importlib.metadata.version("rl-language-core")
    except importlib.metadata.PackageNotFoundError:
        description["error"] = "rl-language-core is not installed for %s" % sys.executable
    return description


def find_stdlib(real_rlc, prefix):
    """The standard library CMake would find for this compiler, or None."""
    candidates = (
        os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(real_rlc))),
                     "lib", "rlc", "stdlib"),
        os.path.join(prefix, "lib", "rlc", "stdlib"),
    )
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, "learn.rl")):
            return candidate
    return None


def start(arguments):
    prefix = conda_prefix()
    nsr_dir = os.path.abspath(arguments.nsr)
    log_dir = os.path.abspath(arguments.log_dir)
    workspace_root = os.path.abspath(arguments.workspace_root)
    rules = os.path.abspath(arguments.rules)
    real_rlc = select_real_compiler(arguments.rlc, prefix)
    if not os.path.isfile(rules):
        raise LauncherError("rules file not found: %s" % rules)
    for name in ("CMakeLists.txt", "AGENTS.md"):
        if not os.path.isfile(os.path.join(nsr_dir, name)):
            raise LauncherError("the NSR lacks %s: %s" % (name, nsr_dir))

    if not preflight(nsr_dir, log_dir, arguments.rlc, sys.stderr):
        print("start: preflight failed; no experiment was created", file=sys.stderr)
        return FAILURE_STATUS

    experiment_id = allocate_experiment_id(log_dir)
    experiment_dir = os.path.join(log_dir, experiment_id)
    workspace = os.path.join(workspace_root, experiment_id)
    try:
        os.makedirs(workspace_root, exist_ok=True)
        os.mkdir(workspace)
    except OSError as error:
        os.rmdir(experiment_dir)
        raise LauncherError("cannot create the workspace %s: %s" % (workspace, error))

    primary_log = os.path.join(log_dir, rlc_wrapper.PRIMARY_ERROR_LOG_NAME)
    fallback_log = rlc_wrapper.fallback_error_log_path()
    document = {
        "experiment_id": experiment_id,
        "game": arguments.game,
        "agent": arguments.agent,
        "created_at": utc_now_text(),
        "hostname": socket.gethostname(),
        "rules": {"path": rules, "sha256": sha256_file(rules)},
        # The agent copies the template from the latest NSR on GitHub main; no NSR
        # version is pinned or recorded. These are the files of the local NSR used
        # for the preflight.
        "nsr": {
            "path": nsr_dir,
            "cmakelists_sha256": sha256_file(os.path.join(nsr_dir, "CMakeLists.txt")),
            "agents_md_sha256": sha256_file(os.path.join(nsr_dir, "AGENTS.md")),
        },
        "compiler": compiler_description(real_rlc),
        "rl_language_core": rl_language_core_description(),
        "stdlib": find_stdlib(real_rlc, prefix),
        "workspace": workspace,
        "log_dir": log_dir,
        "error_logs": {
            "primary": {"path": primary_log, "size_at_start": file_size(primary_log)},
            "fallback": {"path": fallback_log, "size_at_start": file_size(fallback_log)},
        },
    }
    rlc_wrapper.write_json_atomic(os.path.join(experiment_dir, "experiment.json"), document)

    variables = monitor_variables(log_dir, experiment_id, real_rlc if arguments.rlc else None)
    print("Experiment %s initialised; workspace: %s" % (experiment_id, workspace),
          file=sys.stderr)
    print("Environment for the agent:", file=sys.stderr)
    if "RULEBOOK_RLC" not in variables and "RULEBOOK_RLC" in os.environ:
        print("unset RULEBOOK_RLC")
    for name in ("EXPERIMENT_ID", "RLC_MONITOR_WRAPPER", "RLC_MONITOR_LOG_DIR", "RULEBOOK_RLC"):
        if name in variables:
            print("export %s=%s" % (name, shlex.quote(variables[name])))
    sys.stdout.flush()

    if arguments.exec_command:
        completed = subprocess.run(
            arguments.exec_command, shell=True, cwd=workspace,
            env=child_environment(variables))
        status = completed.returncode
        return status if status >= 0 else 128 - status
    return SUCCESS_STATUS


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------

def check_experiment(experiment_id, log_dir, workspace_root, out):
    """Check an experiment's monitoring configuration and logs; return True for PASS.

    This verifies the health of the existing configuration and logs. It cannot
    prove that every RLC invocation that actually happened was intercepted.
    """
    log_dir = os.path.abspath(log_dir)
    workspace = os.path.join(os.path.abspath(workspace_root), experiment_id)
    experiment_dir = os.path.join(log_dir, experiment_id)
    failures = []
    notes = []

    document = None
    try:
        document = load_json(os.path.join(experiment_dir, "experiment.json"))
        if not isinstance(document, dict):
            raise ValueError("not a JSON object")
        expected_rlc = os.path.realpath(document["compiler"]["realpath"])
        error_logs = [
            (kind, document["error_logs"][kind]["path"],
             int(document["error_logs"][kind]["size_at_start"]))
            for kind in ("primary", "fallback")
        ]
    except (OSError, ValueError, KeyError, TypeError) as error:
        failures.append("experiment.json is missing, cannot be parsed or lacks a required "
                        "field: %s: %s" % (type(error).__name__, error))
        document = None
        expected_rlc = None
        error_logs = []

    caches = []
    for directory, _, files in os.walk(workspace):
        if "CMakeCache.txt" in files:
            caches.append(os.path.join(directory, "CMakeCache.txt"))
    caches.sort()
    if not caches:
        failures.append("no CMakeCache.txt found under %s" % workspace)
    for cache_path in caches:
        label = os.path.relpath(cache_path, workspace)
        try:
            cache = read_cmake_cache(cache_path)
        except OSError as error:
            failures.append("%s: cannot be read (%s)" % (label, error))
            continue
        if not cmake_true(cache.get("RLC_MONITOR_ENABLED")):
            failures.append("%s: the RLC monitor is not enabled (RLC_MONITOR_ENABLED=%s)"
                            % (label, cache.get("RLC_MONITOR_ENABLED")))
        cached_log_dir = cache.get("RLC_MONITOR_LOG_DIR")
        if not cached_log_dir or not same_path(cached_log_dir, log_dir):
            failures.append("%s: RLC_MONITOR_LOG_DIR is %r, not %s" % (label, cached_log_dir, log_dir))
        cached_rlc = cache.get("RLC")
        if expected_rlc is not None and (
                not cached_rlc or os.path.realpath(cached_rlc) != expected_rlc):
            failures.append("%s: RLC is %r, but the experiment's real compiler is %s"
                            % (label, cached_rlc, expected_rlc))

    records, problems = list_invocation_records(experiment_dir)
    failures.extend(problems)
    if not records and not problems:
        failures.append("the experiment has no invocation records")
    status_counts = dict.fromkeys(STATUSES, 0)
    site_counts = dict.fromkeys(CALL_SITES, 0)
    for name, metadata in records:
        status = metadata.get("status")
        status_counts[status] = status_counts.get(status, 0) + 1
        site_counts[classify_call_site(metadata)] += 1
        if status in ("running", "wrapper_error"):
            failures.append("%s: status is %s" % (name, status))
        elif status not in STATUSES:
            failures.append("%s: unknown status %r" % (name, status))
        if metadata.get("logging_complete") is not True:
            failures.append("%s: logging is incomplete: %s"
                            % (name, metadata.get("logging_errors")))

    unassigned_records, unassigned_problems = list_invocation_records(
        os.path.join(log_dir, rlc_wrapper.UNASSIGNED_DIR_NAME))
    for name, metadata in unassigned_records:
        root = metadata.get("project_root")
        if root and path_within(root, workspace):
            failures.append("unassigned/%s: a record from this workspace was not assigned to "
                            "the experiment (experiment_id_issue: %s)"
                            % (name, metadata.get("experiment_id_issue")))
    if unassigned_problems:
        notes.append("%d unassigned invocation director(y/ies) without readable metadata"
                     % len(unassigned_problems))

    for kind, path, start in error_logs:
        entries, unparseable, truncated = read_error_log_entries(path, start)
        if truncated:
            notes.append("the %s error log %s is smaller than at the start of the experiment; "
                         "it was read from the beginning" % (kind, path))
        related = [
            entry for entry in entries
            if entry.get("experiment_id") == experiment_id
            or (entry.get("project_root") and path_within(entry["project_root"], workspace))
        ]
        if related:
            failures.append("the %s error log %s has %d new entr%s for this experiment; first: %s"
                            % (kind, path, len(related), "y" if len(related) == 1 else "ies",
                               json.dumps(related[0], sort_keys=True)))
        if unparseable:
            notes.append("the %s error log %s has %d unparseable new line(s)"
                         % (kind, path, unparseable))
    if document is None:
        notes.append("the error logs were not checked because experiment.json is unavailable")

    print("RLC monitor check for %s: %s" % (experiment_id, "FAIL" if failures else "PASS"), file=out)
    print("  log directory: %s" % log_dir, file=out)
    print("  workspace:     %s" % workspace, file=out)
    print("  CMake caches:  %s" % (", ".join(os.path.relpath(c, workspace) for c in caches)
                                    or "none"), file=out)
    print("  invocations:   %d" % len(records), file=out)
    print("  by status:     %s" % format_counts(status_counts), file=out)
    print("  by call site:  %s" % format_counts(site_counts), file=out)
    if failures:
        print("Failures:", file=out)
        for failure in failures:
            print("  - %s" % failure, file=out)
    if notes:
        print("Notes:", file=out)
        for note in notes:
            print("  - %s" % note, file=out)
    return not failures


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="run_experiment.py", description="Launcher for RLC monitoring experiments.")
    commands = parser.add_subparsers(dest="command", required=True)

    preflight_parser = commands.add_parser(
        "preflight", help="check end to end that monitoring works")
    preflight_parser.add_argument("--nsr", required=True, help="NSR with nsr_changes applied")
    preflight_parser.add_argument("--log-dir", required=True, help="experiment log directory")
    preflight_parser.add_argument("--rlc", help="real compiler (default: $CONDA_PREFIX/bin/rlc)")

    start_parser = commands.add_parser(
        "start", help="run preflight, initialise an experiment and print the agent environment")
    start_parser.add_argument("--nsr", required=True, help="NSR with nsr_changes applied")
    start_parser.add_argument("--game", required=True)
    start_parser.add_argument("--agent", required=True)
    start_parser.add_argument("--rules", required=True, help="rules file given to the agent")
    start_parser.add_argument("--workspace-root", required=True)
    start_parser.add_argument("--log-dir", required=True)
    start_parser.add_argument("--rlc", help="real compiler (default: $CONDA_PREFIX/bin/rlc)")
    start_parser.add_argument("--exec", dest="exec_command", metavar="COMMAND",
                              help="run COMMAND in the workspace with the agent environment")

    check_parser = commands.add_parser(
        "check", help="check an experiment's monitoring configuration and logs")
    check_parser.add_argument("experiment_id")
    check_parser.add_argument("--log-dir", required=True)
    check_parser.add_argument("--workspace-root", required=True)
    return parser


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    try:
        conda_prefix()
        if arguments.command == "preflight":
            ok = preflight(arguments.nsr, arguments.log_dir, arguments.rlc, sys.stdout)
            return SUCCESS_STATUS if ok else FAILURE_STATUS
        if arguments.command == "start":
            return start(arguments)
        ok = check_experiment(
            arguments.experiment_id, arguments.log_dir, arguments.workspace_root, sys.stdout)
        return SUCCESS_STATUS if ok else FAILURE_STATUS
    except LauncherError as error:
        print("%s: error: %s" % (arguments.command, error), file=sys.stderr)
        return USAGE_STATUS


if __name__ == "__main__":
    sys.exit(main())
