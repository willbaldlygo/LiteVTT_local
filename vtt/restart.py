"""Restart LiteType in place when the audio system freezes.

When PortAudio deadlocks stopping the mic (see AudioRecorder.stuck), the
frozen thread can't be stopped and no further audio calls are safe, so the
only cure is a fresh process. os.execv replaces this process with a new
LiteType: same process ID, same Terminal window and log, same Accessibility
and microphone permissions, and the frozen thread is gone.

The time of each automatic restart is passed to the new process in an
environment variable, so the new one can say it restarted, and so a mic
that freezes again straight away doesn't cause a restart loop.
"""

import os
import sys
import time

RESTARTED_AT_ENV = "LITETYPE_AUTO_RESTARTED_AT"

# A second freeze sooner than this after an automatic restart means
# restarting isn't helping; ask the user to step in instead of looping.
MIN_SECONDS_BETWEEN_RESTARTS = 120

# Resolved at start-up, while the working directory is still the one
# LiteType was launched from.
_SCRIPT = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""


def last_restart_time(environ=os.environ) -> float | None:
    """When this process was started by an automatic restart, else None."""
    try:
        return float(environ[RESTARTED_AT_ENV])
    except (KeyError, ValueError):
        return None


def can_restart(now: float | None = None, environ=os.environ) -> bool:
    """False if the last automatic restart was too recent to try again."""
    last = last_restart_time(environ)
    if last is None:
        return True
    now = time.time() if now is None else now
    return now - last >= MIN_SECONDS_BETWEEN_RESTARTS


def restart_command() -> list[str]:
    """The command that started this LiteType, to run again."""
    return [sys.executable, _SCRIPT, *sys.argv[1:]]


def restart_now(execv=os.execv, environ=os.environ, now: float | None = None) -> None:
    """Replace this process with a fresh LiteType. Does not return."""
    environ[RESTARTED_AT_ENV] = str(time.time() if now is None else now)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    command = restart_command()
    execv(command[0], command)
