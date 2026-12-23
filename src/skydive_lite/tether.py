"""Child processes that cannot outlive us. A forgotten model server would sit on more than a gigabyte for ever."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess

# The shell ends the program as soon as its own input closes, that is: also when we crash or are killed.
_SCRIPT = 'exec 3<&0; "$@" 3<&- </dev/null & p=$!; (cat <&3 >/dev/null; kill $p) & exec 3<&-; wait $p'


def start(cmd: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(["/bin/sh", "-c", _SCRIPT, "sh", *cmd], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def end(p: subprocess.Popen[bytes], patience: float = 3.0) -> None:
    with contextlib.suppress(OSError):
        p.stdin.close()                     # type: ignore[union-attr]
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(timeout=patience)
    if p.poll() is None:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
