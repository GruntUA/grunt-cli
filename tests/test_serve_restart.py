"""`grunt update` restarts a running `grunt serve` on new runtimes/packages:
serve handles SIGUSR1 by stopping its servers and exec-ing itself anew."""

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from grunt_cli.commands import serve as serve_cmd
from grunt_cli.commands import update as update_cmd

# A stand-in for `grunt serve`: one "server" child, restart on SIGUSR1 like the real one.
FAKE_SERVE = """
import os, signal, subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)", "grunt.main:app"],
    start_new_session=True,
)
def restart(sig, frame):
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)
    child.terminate()
    child.wait()
    os.execv(sys.executable, [sys.executable, *sys.argv])
if "--catch" in sys.argv:
    signal.signal(signal.SIGUSR1, restart)
open(sys.argv[-1], "a").write(f"{os.getpid()} {child.pid}\\n")
while True:
    time.sleep(0.1)
"""


@pytest.fixture
def bench(tmp_path):
    root = tmp_path / "bench"
    (root / "apps" / "grunt" / ".venv" / "lib" / "python3" / "site-packages").mkdir(parents=True)
    (root / "sites" / "a").mkdir(parents=True)
    return root


def _start(bench, tmp_path, *flags):
    script = tmp_path / "bin" / "grunt"
    script.parent.mkdir(exist_ok=True)
    script.write_text(FAKE_SERVE)
    log = tmp_path / "started.log"
    proc = subprocess.Popen([sys.executable, str(script), "serve", *flags, str(log)], cwd=bench)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not log.exists():
        time.sleep(0.05)
    time.sleep(0.2)
    return proc, log


def _starts(log: Path) -> list[tuple[int, int]]:
    return [tuple(map(int, line.split())) for line in log.read_text().splitlines()]


def _cleanup(proc, log):
    for _, child in _starts(log) if log.exists() else []:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child, signal.SIGKILL)
    proc.kill()
    proc.wait()


def test_catches_restart(bench, tmp_path):
    plain, plain_log = _start(bench, tmp_path)
    try:
        assert not serve_cmd.catches_restart(plain.pid)
    finally:
        _cleanup(plain, plain_log)
    plain_log.unlink()
    catching, log = _start(bench, tmp_path, "--catch")
    try:
        assert serve_cmd.catches_restart(catching.pid)
    finally:
        _cleanup(catching, log)


def test_restart_argv_prefers_entry_script(tmp_path):
    script = tmp_path / "grunt"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    with patch.object(sys, "argv", [str(script), "serve", "--port", "9000"]):
        assert serve_cmd._restart_argv() == (str(script), [str(script), "serve", "--port", "9000"])


def test_update_restarts_stale_serve(bench, tmp_path):
    proc, log = _start(bench, tmp_path, "--catch")
    try:
        with patch.object(update_cmd, "_serve_stale", return_value="нові пакети"):
            update_cmd._restart_dev_serve(bench, timeout=15)
        starts = _starts(log)
        assert len(starts) == 2
        (pid1, child1), (pid2, child2) = starts
        assert pid1 == pid2 == proc.pid  # той самий процес у тому ж терміналі
        assert not serve_cmd._running(child1)
        assert serve_cmd._running(child2)
    finally:
        _cleanup(proc, log)


def test_old_serve_without_handler_is_not_killed(bench, tmp_path):
    """SIGUSR1 would kill a serve from an older CLI - leave it, ask for a manual restart."""
    proc, log = _start(bench, tmp_path)
    try:
        with patch.object(update_cmd, "_serve_stale", return_value="старий Python"):
            update_cmd._restart_dev_serve(bench, timeout=5)
        assert proc.poll() is None
        assert len(_starts(log)) == 1
    finally:
        _cleanup(proc, log)


def test_serve_stale_after_package_change(bench, tmp_path):
    proc, log = _start(bench, tmp_path)
    try:
        with patch.object(update_cmd, "_current_node", return_value=None):
            site = next((bench / "apps" / "grunt" / ".venv" / "lib").glob("*/site-packages"))
            old = time.time() - 3600
            os.utime(site, (old, old))
            assert update_cmd._serve_stale(proc.pid, bench) is None
            (site / "new_pkg").mkdir()  # uv sync after the servers started
            assert update_cmd._serve_stale(proc.pid, bench) == "нові пакети"
    finally:
        _cleanup(proc, log)
