"""Shared helpers for the unit tests (standard library only)."""

import contextlib
import json
import os
import shutil
import sys

UNIT_DIR = os.path.dirname(os.path.abspath(__file__))
EC_DIR = os.path.dirname(os.path.dirname(UNIT_DIR))
MONITOR_DIR = os.path.join(EC_DIR, "rlc_monitor")
FIXTURE_NSR = os.path.join(EC_DIR, "tests", "fixtures", "nsr_original")
WRAPPER = os.path.join(MONITOR_DIR, "rlc_wrapper.py")
LAUNCHER = os.path.join(MONITOR_DIR, "run_experiment.py")
FAKE_RLC = os.path.join(UNIT_DIR, "fake_rlc.py")
FAULT_DRIVER = os.path.join(UNIT_DIR, "fault_driver.py")
TIMEOUT = 120

if MONITOR_DIR not in sys.path:
    sys.path.insert(0, MONITOR_DIR)

import rlc_wrapper  # noqa: E402


def shell_quote(value):
    """Single-quote a value for /bin/sh exactly like the CMake-generated launchers."""
    return "'" + value.replace("'", "'\\''") + "'"


def write_script(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o755)


def make_fake_compiler(directory, name="rlc"):
    """Create an executable launcher for fake_rlc.py (the test files carry no exec bit)."""
    path = os.path.join(directory, name)
    write_script(path, "#!/bin/sh\nexec %s %s \"$@\"\n"
                 % (shell_quote(sys.executable), shell_quote(FAKE_RLC)))
    return path


def write_bytes(path, data):
    with open(path, "wb") as handle:
        handle.write(data)


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def read_json(path):
    with open(path, "rb") as handle:
        return json.loads(handle.read().decode("utf-8"))


def write_json(path, document):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)


def read_json_lines(path, start=0):
    try:
        with open(path, "rb") as handle:
            handle.seek(start)
            data = handle.read()
    except FileNotFoundError:
        return []
    return [json.loads(line.decode("utf-8")) for line in data.splitlines() if line.strip()]


def invocation_dirs(directory):
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    return [os.path.join(directory, name) for name in names if name.startswith("invocation_")]


def remove_tree(path):
    """Remove a directory tree, including read-only directories left by a failed test."""
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        os.chmod(path, 0o755)
        for root, directories, _ in os.walk(path):
            for name in directories:
                child = os.path.join(root, name)
                if not os.path.islink(child):
                    os.chmod(child, 0o755)
        shutil.rmtree(path, ignore_errors=True)
    else:
        os.unlink(path)


def running_as_root():
    return os.geteuid() == 0


@contextlib.contextmanager
def unwritable_log_dir(log_dir):
    """Yield a log directory the wrapper cannot write to.

    Permission bits do not restrict root, so as root the log directory is
    replaced by a path to a regular file, under which nothing can be created.
    """
    if running_as_root():
        path = log_dir.rstrip(os.sep) + ".regular-file"
        write_bytes(path, b"not a directory\n")
        try:
            yield path
        finally:
            os.unlink(path)
        return
    directories = [root for root, _, _ in os.walk(log_dir)]
    for directory in directories:
        os.chmod(directory, 0o555)
    try:
        yield log_dir
    finally:
        for directory in directories:
            os.chmod(directory, 0o755)


class FallbackLog:
    """Track what this test run appends to the fixed fallback error log."""

    def __init__(self):
        self.path = rlc_wrapper.fallback_error_log_path()
        self.existed = os.path.exists(self.path)
        self.start = os.path.getsize(self.path) if self.existed else 0

    def size(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def entries_since(self, offset):
        return read_json_lines(self.path, offset)

    def restore(self, owned_root):
        """Undo this run's appends if every appended entry belongs to owned_root."""
        if not os.path.exists(self.path):
            return
        try:
            entries = self.entries_since(self.start)
        except ValueError:
            return
        owned = (owned_root, os.path.realpath(owned_root))

        def ours(entry):
            root = entry.get("project_root") or ""
            return any(root.startswith(prefix) for prefix in owned)

        if not all(ours(entry) for entry in entries):
            return
        if self.existed:
            os.truncate(self.path, self.start)
        else:
            os.unlink(self.path)
