"""Tests for vtt.restart: LiteType restarting itself after the mic freezes."""

import os
import subprocess
import sys
import textwrap

from vtt import restart


class TestCanRestart:
    def test_first_freeze_can_restart(self):
        assert restart.can_restart(now=1000.0, environ={})

    def test_freeze_soon_after_an_automatic_restart_does_not_loop(self):
        env = {restart.RESTARTED_AT_ENV: "1000"}
        assert not restart.can_restart(now=1000.0 + 30, environ=env)

    def test_freeze_long_after_an_automatic_restart_can_restart_again(self):
        env = {restart.RESTARTED_AT_ENV: "1000"}
        later = 1000.0 + restart.MIN_SECONDS_BETWEEN_RESTARTS
        assert restart.can_restart(now=later, environ=env)

    def test_garbled_timestamp_is_ignored(self):
        env = {restart.RESTARTED_AT_ENV: "not-a-time"}
        assert restart.last_restart_time(env) is None
        assert restart.can_restart(now=1000.0, environ=env)


class TestRestartNow:
    def test_reruns_the_same_command_and_records_the_time(self):
        calls = []
        env = {}
        restart.restart_now(execv=lambda path, args: calls.append((path, args)),
                            environ=env, now=1234.5)
        assert env[restart.RESTARTED_AT_ENV] == "1234.5"
        path, args = calls[0]
        assert path == sys.executable
        assert args == restart.restart_command()
        assert os.path.isabs(args[1])

    def test_real_exec_replaces_the_process(self, tmp_path):
        """End to end with os.execv: a script that restarts itself once must
        come back as the same process, with the restart time set."""
        script = tmp_path / "fake_litetype.py"
        script.write_text(textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {os.getcwd()!r})
            from vtt import restart
            if restart.last_restart_time() is None:
                print("first run", os.getpid(), flush=True)
                restart.restart_now()
            print("restarted", os.getpid(), flush=True)
        """))
        env = {k: v for k, v in os.environ.items() if k != restart.RESTARTED_AT_ENV}
        out = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=30)
        lines = out.stdout.split()
        assert out.returncode == 0, out.stderr
        assert lines[0] == "first" and lines[3] == "restarted"
        assert lines[2] == lines[4]  # same process ID
