#!/usr/bin/env python3
"""Transparent logging wrapper for the Rulebook compiler (RLC).

Usage:

    python3 rlc_wrapper.py --real-rlc PATH --log-dir PATH --project-root PATH -- RLC_ARGS...

The wrapper runs the real compiler with RLC_ARGS and with the caller's stdin,
working directory, environment and inherited file descriptors. It captures the
compiler's stdout and stderr, writes the same bytes to its own stdout and
stderr, and exits with the compiler's exit status, or dies from the same signal.

Before the compiler runs, the wrapper writes a "running" record and snapshots
the project's source files. Afterwards it saves the outputs and the final
status. Logging is fail-open: a logging failure never changes the compiler's
outputs or exit status. Problems that cannot be written to the invocation
record go to an out-of-band error log (JSON Lines).

The wrapper writes nothing of its own to stdout or stderr, except the message
for a configuration error (the real compiler is missing or not executable, or
its path leads back to the wrapper); it then exits with status 127 without
running any compiler.

The log layout and the metadata fields are described in README.md.
"""

import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

try:
    import resource
except ImportError:  # pragma: no cover - resource exists on every POSIX system
    resource = None

CONFIGURATION_ERROR_STATUS = 127
EXPERIMENT_ID_PATTERN = re.compile(r"experiment_[0-9]+")
PRIMARY_ERROR_LOG_NAME = "monitor_errors.log"
UNASSIGNED_DIR_NAME = "unassigned"
MONITORED_LAUNCHER_NAME = "rlc-monitored"
OPTION_NAMES = ("--real-rlc", "--log-dir", "--project-root")
FORWARDED_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")
# Signals whose default action dumps core. When the compiler dies from one of
# them, the wrapper re-raises the signal with core dumps disabled, so that no
# core file of the Python interpreter appears next to the compiler's own.
CORE_DUMP_SIGNALS = (
    "SIGQUIT", "SIGILL", "SIGTRAP", "SIGABRT", "SIGBUS",
    "SIGFPE", "SIGSEGV", "SIGSYS", "SIGXCPU", "SIGXFSZ",
)


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def fallback_error_log_path():
    """Return the fixed per-user fallback error log.

    The path deliberately ignores TMPDIR, so that the experiment checks always
    know where to look for it.
    """
    return "/tmp/rlc_monitor_errors_%d.log" % os.getuid()


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def format_utc(moment):
    """ISO 8601 UTC timestamp with microseconds, for example 2026-11-27T14:03:00.123456Z."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def current_directory():
    try:
        return os.getcwd()
    except OSError:  # the working directory was removed
        return None


def resolve_path(base, path):
    """Return path made absolute against base (when possible) and normalised."""
    if not os.path.isabs(path) and base is not None:
        path = os.path.join(base, path)
    return os.path.normpath(path)


def is_within(path, root):
    """True if the absolute path is root itself or lies below it."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def signal_name(number):
    try:
        return signal.Signals(number).name
    except ValueError:
        return "SIG%d" % number


def write_file_bytes(path, data):
    """Write bytes to a new file. Every file the wrapper saves goes through here."""
    with open(path, "wb") as handle:
        handle.write(data)


def write_json_atomic(path, document):
    """Write JSON to a temporary file in the same directory, then rename it into place."""
    data = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("ascii")
    directory, name = os.path.split(path)
    temporary = os.path.join(
        directory, ".%s.%d.%s.tmp" % (name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        write_file_bytes(temporary, data)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def ensure_directory(path):
    """Create one directory level; an existing directory is fine.

    Only one level is created, so a missing log directory is never created by
    accident.
    """
    try:
        os.mkdir(path)
    except FileExistsError:
        if not os.path.isdir(path):
            raise


def parent_command_line(ppid):
    """Best effort: the parent's command line from /proc (Linux), else None."""
    try:
        with open("/proc/%d/cmdline" % ppid, "rb") as handle:
            raw = handle.read()
    except OSError:
        return None
    if not raw:
        return None
    return [os.fsdecode(part) for part in raw.rstrip(b"\0").split(b"\0")]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parse_command_line(argv):
    """Split argv into the wrapper options and the arguments for the compiler.

    Everything after the first "--" is passed to the compiler unchanged. The
    parsing is done by hand because argparse writes its own messages to stderr.
    A missing or empty option value counts as an absent option.
    """
    options = dict.fromkeys(OPTION_NAMES)
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return options, list(argv[index + 1:])
        name, has_value, value = token.partition("=")
        if name not in options:
            break
        if not has_value:
            if index + 1 >= len(argv) or argv[index + 1] == "--":
                index += 1
                continue
            index += 1
            value = argv[index]
        options[name] = value or None
        index += 1
    # Without a "--" separator the remaining tokens are the compiler arguments.
    return options, list(argv[index:])


def classify_arguments(arguments):
    """Return (explicit .rl input arguments, include directory arguments).

    RLC accepts include directories as "-i DIR", "-i=DIR", "--i DIR" and
    "--i=DIR" (it rejects "-iDIR" and "--include"). Positional arguments ending
    in ".rl" are source inputs; the value of "-o" is an output, not an input.
    """
    inputs = []
    includes = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in ("-i", "--i"):
            if index + 1 < len(arguments):
                includes.append(arguments[index + 1])
            index += 2
            continue
        if argument in ("-o", "--o"):
            index += 2
            continue
        if argument.startswith(("-i=", "--i=")):
            includes.append(argument.split("=", 1)[1])
        elif argument.endswith(".rl") and not argument.startswith("-"):
            inputs.append(argument)
        index += 1
    return inputs, includes


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------

class SignalForwarder:
    """Forward SIGINT, SIGTERM and SIGHUP received by the wrapper to the compiler.

    A signal that arrives before the compiler has started is remembered and
    sent as soon as it starts. A signal that the caller set to be ignored stays
    ignored, so the compiler inherits that disposition just as it would when
    called directly.
    """

    def __init__(self):
        self.child = None
        self.pending = []

    def install(self):
        for name in FORWARDED_SIGNALS:
            number = getattr(signal, name, None)
            if number is None:
                continue
            try:
                if signal.getsignal(number) == signal.SIG_IGN:
                    continue
                signal.signal(number, self._forward)
            except (OSError, RuntimeError, ValueError):
                pass

    def _forward(self, number, frame):
        child = self.child
        if child is None:
            self.pending.append(number)
            return
        try:
            child.send_signal(number)  # does nothing once the child has been reaped
        except OSError:
            pass

    def attach(self, child):
        self.child = child
        pending, self.pending = self.pending, []
        for number in pending:
            try:
                child.send_signal(number)
            except OSError:
                pass


def exit_like(returncode):
    """Leave the process with the compiler's exit status, or die from its signal.

    os._exit is used so that interpreter shutdown cannot add output (for
    example a broken-pipe message about stdout) after the compiler's bytes.
    """
    if returncode >= 0:
        os._exit(returncode)
    number = -returncode
    if signal_name(number) in CORE_DUMP_SIGNALS and resource is not None:
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_CORE)
            resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
        except (OSError, ValueError):
            pass
    try:
        signal.signal(number, signal.SIG_DFL)
    except (OSError, RuntimeError, ValueError):
        pass  # for example SIGKILL, whose disposition cannot be changed
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [number])
    except (AttributeError, OSError, ValueError):
        pass
    os.kill(os.getpid(), number)
    os._exit(128 + number)  # only reached if the signal did not end the process


# ---------------------------------------------------------------------------
# Invocation record
# ---------------------------------------------------------------------------

class Invocation:
    """One wrapped compiler call and the state of its record."""

    def __init__(self, options, compiler_args):
        self.started = utc_now()
        self.cwd = current_directory()
        self.real_rlc = options["--real-rlc"]
        self.log_dir = self._absolute(options["--log-dir"])
        self.project_root = self._absolute(options["--project-root"])
        self.compiler_args = compiler_args
        self.experiment_id = os.environ.get("EXPERIMENT_ID")
        self.invocation_id = None
        self.invocation_dir = None
        self.record_root = None
        self.logging_errors = []
        ppid = os.getppid()
        self.metadata = {
            "invocation_id": None,
            "experiment_id": self.experiment_id,
            "experiment_id_issue": None,
            "status": "running",
            "logging_complete": False,
            "logging_errors": [],
            "started_at": format_utc(self.started),
            "finished_at": None,
            "duration_ms": None,
            "cwd": self.cwd,
            "project_root": self.project_root,
            "real_rlc": self.real_rlc,
            "arguments": list(compiler_args),
            "pid": os.getpid(),
            "ppid": ppid,
            "parent_cmdline": parent_command_line(ppid),
            "exit_code": None,
            "project_snapshot_id": None,
            "extra_inputs": [],
            "include_dirs_outside_project": [],
            "stdout_size_bytes": None,
            "stdout_sha256": None,
            "stderr_size_bytes": None,
            "stderr_sha256": None,
        }

    def _absolute(self, path):
        if path is None:
            return None
        return resolve_path(self.cwd, path)


def append_json_line(path, entry, mode):
    data = (json.dumps(entry, sort_keys=True) + "\n").encode("ascii")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view):]
    finally:
        os.close(descriptor)


def report_error(invocation, message):
    """Append a problem to the primary error log, or else to the fallback log.

    If neither can be written, the problem is silently dropped.
    """
    entry = {
        "timestamp": format_utc(utc_now()),
        "experiment_id": invocation.experiment_id,
        "invocation_id": invocation.invocation_id,
        "project_root": invocation.project_root,
        "message": message,
    }
    if invocation.log_dir is not None:
        try:
            append_json_line(
                os.path.join(invocation.log_dir, PRIMARY_ERROR_LOG_NAME), entry, 0o644)
            return
        except Exception:
            pass
    try:
        append_json_line(fallback_error_log_path(), entry, 0o600)
    except Exception:
        pass


def add_logging_error(invocation, message):
    """Record a logging problem in the invocation record and in the error log."""
    invocation.logging_errors.append(message)
    report_error(invocation, message)


def guarded(invocation, step, function, *args):
    """Run a logging step; an unexpected exception becomes a logging error."""
    try:
        function(invocation, *args)
    except Exception as error:
        add_logging_error(invocation, "%s failed unexpectedly: %r" % (step, error))


def resolve_record_root(log_dir, experiment_id):
    """Return (directory that receives the record, experiment_id_issue)."""
    if not experiment_id:
        issue = "missing"
    elif EXPERIMENT_ID_PATTERN.fullmatch(experiment_id) is None:
        issue = "invalid"
    elif not os.path.isfile(os.path.join(log_dir, experiment_id, "experiment.json")):
        issue = "not_initialized"
    else:
        return os.path.join(log_dir, experiment_id), None
    return os.path.join(log_dir, UNASSIGNED_DIR_NAME), issue


def create_invocation_directory(record_root, started):
    """Create invocation_<UTC timestamp>_<short uuid4> exclusively."""
    stamp = started.strftime("%Y%m%dT%H%M%S%fZ")
    for _ in range(10):
        invocation_id = "invocation_%s_%s" % (stamp, uuid.uuid4().hex[:8])
        path = os.path.join(record_root, invocation_id)
        try:
            os.mkdir(path)
        except FileExistsError:
            continue
        return invocation_id, path
    raise OSError("no unused invocation directory name after 10 attempts")


def write_metadata(invocation):
    invocation.metadata["logging_errors"] = list(invocation.logging_errors)
    try:
        write_json_atomic(
            os.path.join(invocation.invocation_dir, "metadata.json"), invocation.metadata)
    except Exception as error:
        report_error(invocation, "cannot write metadata.json: %s" % error)


def open_record(invocation):
    """Create the invocation directory and write the initial "running" metadata.

    Returns False if no invocation directory could be created.
    """
    record_root, issue = resolve_record_root(invocation.log_dir, invocation.experiment_id)
    invocation.metadata["experiment_id_issue"] = issue
    try:
        if issue is not None:
            ensure_directory(record_root)
        invocation_id, path = create_invocation_directory(record_root, invocation.started)
    except Exception as error:
        report_error(
            invocation, "cannot create an invocation record in %s: %s" % (record_root, error))
        return False
    invocation.record_root = record_root
    invocation.invocation_id = invocation_id
    invocation.invocation_dir = path
    invocation.metadata["invocation_id"] = invocation_id
    write_metadata(invocation)
    return True


# ---------------------------------------------------------------------------
# Source snapshots
# ---------------------------------------------------------------------------

def read_project_sources(project_root):
    """Read the *.rl files directly in project_root; return (snapshot id, files).

    The id is the SHA-256 over, for each file sorted by relative path, the path
    bytes, a NUL byte, the content bytes and a NUL byte. It depends neither on
    absolute paths nor on modification times.
    """
    names = []
    with os.scandir(project_root) as entries:
        for entry in entries:
            if entry.name.endswith(".rl") and entry.is_file():
                names.append(entry.name)
    names.sort()
    digest = hashlib.sha256()
    files = []
    for name in names:
        with open(os.path.join(project_root, name), "rb") as handle:
            data = handle.read()
        digest.update(os.fsencode(name) + b"\0")
        digest.update(data + b"\0")
        files.append((name, data))
    return digest.hexdigest(), files


def store_project_snapshot(snapshots, snapshot_id, files):
    """Store the files under snapshots/project/<snapshot_id>/ unless already there.

    The copy is written to a temporary directory and renamed to its final name;
    if another invocation got there first, our copy is discarded (the content
    is identical by definition).
    """
    project_dir = os.path.join(snapshots, "project")
    final = os.path.join(project_dir, snapshot_id)
    if os.path.isdir(final):
        return
    ensure_directory(snapshots)
    ensure_directory(project_dir)
    temporary = os.path.join(
        project_dir, ".tmp-%s-%d-%s" % (snapshot_id[:12], os.getpid(), uuid.uuid4().hex[:8]))
    os.mkdir(temporary)
    try:
        for name, data in files:
            write_file_bytes(os.path.join(temporary, name), data)
        try:
            os.rename(temporary, final)
            temporary = None
        except OSError:
            if not os.path.isdir(final):
                raise
    finally:
        if temporary is not None:
            shutil.rmtree(temporary, ignore_errors=True)


def store_extra_input(snapshots, digest, data):
    """Store an extra input file as snapshots/extra/<sha256>.rl unless already there."""
    extra_dir = os.path.join(snapshots, "extra")
    final = os.path.join(extra_dir, digest + ".rl")
    if os.path.isfile(final):
        return
    ensure_directory(snapshots)
    ensure_directory(extra_dir)
    temporary = os.path.join(
        extra_dir, ".tmp-%s-%d-%s" % (digest[:12], os.getpid(), uuid.uuid4().hex[:8]))
    try:
        write_file_bytes(temporary, data)
        if os.path.isfile(final):
            return  # another invocation stored the same content meanwhile
        os.rename(temporary, final)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def take_snapshot(invocation):
    """Snapshot the project sources and the extra inputs before compiling."""
    snapshots = os.path.join(invocation.record_root, "snapshots")
    metadata = invocation.metadata
    covered = set()
    if invocation.project_root is None:
        add_logging_error(invocation, "project snapshot skipped: --project-root is missing")
    else:
        try:
            snapshot_id, files = read_project_sources(invocation.project_root)
            store_project_snapshot(snapshots, snapshot_id, files)
        except Exception as error:
            add_logging_error(
                invocation,
                "project snapshot failed for %s: %s" % (invocation.project_root, error))
        else:
            metadata["project_snapshot_id"] = snapshot_id
            covered = {
                os.path.realpath(os.path.join(invocation.project_root, name))
                for name, _ in files
            }

    inputs, includes = classify_arguments(invocation.compiler_args)
    extra_inputs = []
    seen = set()
    for argument in inputs:
        path = resolve_path(invocation.cwd, argument)
        if path in seen or os.path.realpath(path) in covered:
            continue
        seen.add(path)
        entry = {"original_path": path, "sha256": None}
        extra_inputs.append(entry)
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except FileNotFoundError:
            continue  # nothing to save; the compiler reports the missing file itself
        except Exception as error:
            add_logging_error(invocation, "cannot read extra input %s: %s" % (path, error))
            continue
        digest = hashlib.sha256(data).hexdigest()
        try:
            store_extra_input(snapshots, digest, data)
        except Exception as error:
            add_logging_error(invocation, "cannot store extra input %s: %s" % (path, error))
        else:
            entry["sha256"] = digest
    metadata["extra_inputs"] = extra_inputs

    project = None
    if invocation.project_root is not None:
        project = os.path.realpath(invocation.project_root)
    outside = []
    for value in includes:
        path = resolve_path(invocation.cwd, value)
        if project is not None and is_within(os.path.realpath(path), project):
            continue  # covered by the project snapshot
        if path not in outside:
            outside.append(path)
    metadata["include_dirs_outside_project"] = outside


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------

def configuration_problem(real_rlc):
    """Describe a configuration error, or return None if the real compiler is usable."""
    if real_rlc is None:
        return "--real-rlc is missing"
    resolved = os.path.realpath(real_rlc)
    wrapper = os.path.realpath(os.path.abspath(__file__))
    if resolved == wrapper or os.path.basename(resolved) == MONITORED_LAUNCHER_NAME:
        return ("the real RLC %s resolves to the monitoring wrapper (%s); "
                "refusing to call it recursively" % (real_rlc, resolved))
    if not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return "the real RLC %s does not exist or is not executable" % real_rlc
    return None


def configuration_error(invocation, problem):
    """Report a configuration error on stderr and in the log; return status 127."""
    try:
        sys.stderr.write(
            "rlc_wrapper: configuration error: %s. No compiler was run.\n" % problem)
        sys.stderr.flush()
    except Exception:
        pass
    message = "configuration error: %s" % problem
    if invocation.invocation_dir is None and invocation.log_dir is not None:
        open_record(invocation)
    if invocation.invocation_dir is None:
        report_error(invocation, message)
    else:
        invocation.logging_errors.append(message)
        invocation.metadata["status"] = "wrapper_error"
        invocation.metadata["finished_at"] = format_utc(utc_now())
        invocation.metadata["logging_complete"] = False
        write_metadata(invocation)
    return CONFIGURATION_ERROR_STATUS


def finish_record(invocation, returncode, stdout_data, stderr_data, duration_ms):
    """Save the outputs and write the final metadata."""
    for name, data in (("stdout.txt", stdout_data), ("stderr.txt", stderr_data)):
        try:
            write_file_bytes(os.path.join(invocation.invocation_dir, name), data)
        except Exception as error:
            add_logging_error(invocation, "cannot save %s: %s" % (name, error))
    metadata = invocation.metadata
    if returncode < 0:
        metadata["status"] = "signaled"
        metadata["signal"] = signal_name(-returncode)
        metadata["exit_code"] = None
    else:
        metadata["status"] = "success" if returncode == 0 else "failed"
        metadata["exit_code"] = returncode
    metadata["finished_at"] = format_utc(utc_now())
    metadata["duration_ms"] = duration_ms
    metadata["stdout_size_bytes"] = len(stdout_data)
    metadata["stdout_sha256"] = hashlib.sha256(stdout_data).hexdigest()
    metadata["stderr_size_bytes"] = len(stderr_data)
    metadata["stderr_sha256"] = hashlib.sha256(stderr_data).hexdigest()
    metadata["logging_complete"] = not invocation.logging_errors
    write_metadata(invocation)


def forward_output(stdout_data, stderr_data):
    """Write the compiler's bytes to the wrapper's own stdout and stderr."""
    for stream, data in ((sys.stdout, stdout_data), (sys.stderr, stderr_data)):
        if stream is None:
            continue
        try:
            if data:
                stream.buffer.write(data)
            stream.buffer.flush()
        except (AttributeError, OSError, ValueError):
            pass  # the reader is gone (for example a killed parent): nobody to deliver to


def main(argv):
    """Run one wrapped compiler call; return the compiler's returncode (negative: signal)."""
    forwarder = SignalForwarder()
    forwarder.install()
    options, compiler_args = parse_command_line(argv)
    invocation = Invocation(options, compiler_args)

    problem = configuration_problem(invocation.real_rlc)
    if problem is not None:
        return configuration_error(invocation, problem)

    if invocation.log_dir is None:
        report_error(invocation, "--log-dir is missing: the invocation is not recorded")
    elif open_record(invocation):
        guarded(invocation, "source snapshot", take_snapshot)
        write_metadata(invocation)  # still "running", now with the snapshot fields

    started = time.monotonic()
    try:
        # executable= runs exactly the validated file (no PATH search), while
        # argv[0] stays as given, as in a direct call.
        child = subprocess.Popen(
            [invocation.real_rlc] + compiler_args,
            executable=os.path.abspath(invocation.real_rlc),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=False,
        )
    except OSError as error:
        return configuration_error(
            invocation, "cannot execute the real RLC %s: %s" % (invocation.real_rlc, error))
    forwarder.attach(child)
    stdout_data, stderr_data = child.communicate()
    duration_ms = int(round((time.monotonic() - started) * 1000))

    if invocation.invocation_dir is not None:
        guarded(invocation, "final record", finish_record,
                child.returncode, stdout_data, stderr_data, duration_ms)
    forward_output(stdout_data, stderr_data)
    return child.returncode


def run():
    exit_like(main(sys.argv[1:]))


if __name__ == "__main__":
    run()
