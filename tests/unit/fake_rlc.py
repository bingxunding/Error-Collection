"""Fake compiler for the wrapper unit tests.

The behaviour is controlled through environment variables, so that the command
line can be anything a real RLC invocation would receive:

  FAKE_RLC_STDOUT_FILE, FAKE_RLC_STDERR_FILE
                      write the bytes of these files to stdout and stderr
  FAKE_RLC_REPEAT     write both outputs this many times, alternating (default 1)
  FAKE_RLC_ECHO       if set, finally write a JSON report to stdout: arguments,
                      working directory, stdin bytes, FAKE_RLC_MARKER and the
                      start-up dispositions of SIGINT, SIGTERM and SIGHUP
  FAKE_RLC_READY_FILE create this file once running
  FAKE_RLC_WAIT_FILE  before finishing, wait (up to 60 s) until this file exists
  FAKE_RLC_SLEEP      before finishing, sleep this many seconds
  FAKE_RLC_SIGNAL     finish by sending this signal (for example SIGTERM) to itself
  FAKE_RLC_EXIT       exit status (default 0)
"""

import json
import os
import signal
import sys
import time

WATCHED_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


def disposition(handler):
    if handler == signal.SIG_IGN:
        return "ignored"
    if handler in (signal.SIG_DFL, signal.default_int_handler):
        return "default"
    return "handled"


def read_file(path):
    if not path:
        return b""
    with open(path, "rb") as handle:
        return handle.read()


def main():
    environment = os.environ
    dispositions = {}
    for name in WATCHED_SIGNALS:
        number = getattr(signal, name)
        dispositions[name] = disposition(signal.getsignal(number))
        if dispositions[name] != "ignored":
            # Behave like a C program: the default action ends the process.
            signal.signal(number, signal.SIG_DFL)

    ready = environment.get("FAKE_RLC_READY_FILE")
    if ready:
        with open(ready, "w"):
            pass

    stdout_data = read_file(environment.get("FAKE_RLC_STDOUT_FILE"))
    stderr_data = read_file(environment.get("FAKE_RLC_STDERR_FILE"))
    for _ in range(int(environment.get("FAKE_RLC_REPEAT", "1"))):
        sys.stdout.buffer.write(stdout_data)
        sys.stdout.buffer.flush()
        sys.stderr.buffer.write(stderr_data)
        sys.stderr.buffer.flush()

    if environment.get("FAKE_RLC_ECHO"):
        report = {
            "arguments": sys.argv[1:],
            "cwd": os.getcwd(),
            "stdin_hex": sys.stdin.buffer.read().hex(),
            "marker": environment.get("FAKE_RLC_MARKER"),
            "signals": dispositions,
        }
        sys.stdout.buffer.write(json.dumps(report, sort_keys=True).encode("ascii"))
        sys.stdout.buffer.flush()

    wait_file = environment.get("FAKE_RLC_WAIT_FILE")
    if wait_file:
        deadline = time.monotonic() + 60
        while not os.path.exists(wait_file) and time.monotonic() < deadline:
            time.sleep(0.02)
    time.sleep(float(environment.get("FAKE_RLC_SLEEP", "0")))

    name = environment.get("FAKE_RLC_SIGNAL")
    if name:
        number = getattr(signal, name)
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)
        time.sleep(10)  # not reached: the signal ends the process
    sys.exit(int(environment.get("FAKE_RLC_EXIT", "0")))


if __name__ == "__main__":
    main()
