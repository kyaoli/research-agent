"""Execute a task child with a Linux parent-death signal."""

import ctypes
import os
import signal
import sys


def main() -> None:
    parent = int(sys.argv[1])
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Could not arm parent-death signal")
    if os.getppid() != parent:
        raise SystemExit(125)
    os.execvp(sys.argv[2], sys.argv[2:])


if __name__ == "__main__":
    main()
