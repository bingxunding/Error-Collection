"""Run the wrapper with a write failure injected for one output file name.

    python3 fault_driver.py FILE_NAME WRAPPER_ARGUMENTS...

Every write of a file called FILE_NAME (for example stdout.txt) raises
"No space left on device"; everything else behaves as in rlc_wrapper.py.
"""

import errno
import os
import sys

UNIT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(UNIT_DIR)), "rlc_monitor"))

import rlc_wrapper  # noqa: E402


def main():
    failing_name = sys.argv[1]
    original = rlc_wrapper.write_file_bytes

    def write_file_bytes(path, data):
        if os.path.basename(path) == failing_name:
            raise OSError(errno.ENOSPC, "No space left on device (injected by the test)")
        original(path, data)

    rlc_wrapper.write_file_bytes = write_file_bytes
    rlc_wrapper.exit_like(rlc_wrapper.main(sys.argv[2:]))


if __name__ == "__main__":
    main()
