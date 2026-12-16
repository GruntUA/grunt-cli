"""grunt serve — запуск dev серверів."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from os import killpg
from pathlib import Path

import click

from grunt_cli.helpers import console, get_bench_dir, run_mise_popen


def _kill_port(port: int) -> None:
    """Kill any process occupying the given port."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        pids = result.stdout.strip().split()
        if pids:
            console.print(f"  [dim]Звільняю порт {port} (PID: {', '.join(pids)})[/dim]")
            for pid in pids:
                with contextlib.suppress(ProcessLookupError, ValueError):
                    os.kill(int(pid), signal.SIGTERM)
            time.sleep(0.5)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


def _group_alive(pgid: int) -> bool:
    try:
        killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


# Command-line markers of the dev processes `grunt serve` spawns (via mise) in apps/grunt.
_DEV_PROCESS_MARKERS = ("grunt.tasks.worker:broker", "grunt.main:app")


def _find_stale_processes(grunt_dir: Path) -> set[int]:
    """Process groups of leftover backend/worker processes from a previous `grunt serve`.

    Children run in their own sessions, so if `grunt serve` died without cleanup
    (SIGKILL, lost terminal) they keep running. uvicorn is caught by the port check,
    but the TaskIQ worker holds no port and would pile up — match by cwd + cmdline.
    """
    target = grunt_dir.resolve()
    own_pgid = os.getpgrp()
    pgids: set[int] = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if not any(m in cmdline for m in _DEV_PROCESS_MARKERS):
                continue
            if Path(os.readlink(entry / "cwd")).resolve() != target:
                continue
            pgid = os.getpgid(int(entry.name))
        except OSError:
            continue
        if pgid != own_pgid:
            pgids.add(pgid)
    return pgids


def _kill_stale_processes(grunt_dir: Path) -> None:
    """Terminate leftovers of a previous `grunt serve` for this bench (Linux only)."""
    if not Path("/proc").is_dir():
        return
    pgids = _find_stale_processes(grunt_dir)
    if not pgids:
        return
    console.print(
        "  [dim]Зупиняю залишки попереднього запуску "
        f"(PGID: {', '.join(map(str, sorted(pgids)))})[/dim]"
    )
    for pgid in pgids:
        with contextlib.suppress(OSError):
            killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and any(_group_alive(g) for g in pgids):
        time.sleep(0.2)
    for pgid in pgids:
        with contextlib.suppress(OSError):
            killpg(pgid, signal.SIGKILL)


def _find_old_supervisors(bench_dir: Path) -> list[int]:
    """Earlier `grunt serve` processes of this bench (run from it or a site in it).

    Killing only their children is not enough: a supervisor stopped with
    Ctrl+Z ignores even SIGTERM until resumed, and would hang there forever.
    """
    bench = bench_dir.resolve()
    me = os.getpid()
    ancestors = {me, os.getppid()}
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) in ancestors:
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            cwd = Path(os.readlink(entry / "cwd")).resolve()
        except OSError:
            continue
        names = [Path(a.decode(errors="replace")).name for a in argv[:3]]
        if "grunt" not in names or b"serve" not in argv:
            continue
        if cwd == bench or bench in cwd.parents:
            found.append(int(entry.name))
    return found


# `grunt update` sends it to a running `grunt serve` to restart it on new runtimes.
RESTART_SIGNAL = signal.SIGUSR1


def _restart_argv() -> tuple[str, list[str]]:
    """What to exec to start this same `grunt serve` anew.

    The entry script, not ``sys.executable``: its shebang names the interpreter
    of the reinstalled uv tool, while ``sys.executable`` is the old one.
    """
    script = sys.argv[0]
    if os.sep not in script:
        script = shutil.which(script) or script
    if os.path.isfile(script) and os.access(script, os.X_OK):
        return script, [script, *sys.argv[1:]]
    # python -m grunt_cli … - nothing better than the same interpreter
    return sys.executable, [sys.executable, *sys.orig_argv[1:]]


def catches_restart(pid: int) -> bool:
    """Whether a `grunt serve` handles RESTART_SIGNAL (older ones die from it)."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("SigCgt:"):
                return bool(int(line.split()[1], 16) >> (RESTART_SIGNAL - 1) & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


def _running(pid: int) -> bool:
    """Alive and not a zombie (an exited child its parent has not reaped yet)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ("Z", "X")


def _stop_old_supervisors(bench_dir: Path) -> None:
    if not Path("/proc").is_dir():
        return
    pids = _find_old_supervisors(bench_dir)
    if not pids:
        return
    console.print(f"  [dim]Зупиняю попередній grunt serve (PID: {', '.join(map(str, pids))})[/dim]")
    for pid in pids:
        for sig in (signal.SIGTERM, signal.SIGCONT):  # CONT: розбудити зупиненого (Ctrl+Z)
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and any(_running(p) for p in pids):
        time.sleep(0.2)
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


@click.command()
@click.option("--host", default="0.0.0.0", show_default=True, help="Bind host для backend")
@click.option("--port", default=8000, show_default=True, help="Порт backend")
@click.option("--no-reload", "no_reload", is_flag=True, help="Вимкнути auto-reload")
@click.option("--backend-only", "backend_only", is_flag=True, help="Тільки FastAPI")
@click.option("--frontend-only", "frontend_only", is_flag=True, help="Тільки Vite")
def serve(
    host: str,
    port: int,
    no_reload: bool,
    backend_only: bool,
    frontend_only: bool,
) -> None:
    """Запускає dev сервери (backend + frontend)."""
    bench_dir = get_bench_dir()

    if bench_dir is None:
        console.print("[red]✗[/red] Bench не знайдено. Перейди у директорію Grunt-проекту.")
        raise SystemExit(1)

    _serve_bench(bench_dir, host, port, no_reload, backend_only, frontend_only)


def _serve_bench(
    bench_dir: Path,
    host: str,
    port: int,
    no_reload: bool,
    backend_only: bool,
    frontend_only: bool,
) -> None:
    """Запуск серверів у bench-режимі (мультисайтовість)."""
    grunt_dir = bench_dir / "apps" / "grunt"

    if not grunt_dir.exists():
        console.print(f"[red]✗[/red] Grunt framework не знайдено: {grunt_dir}")
        raise SystemExit(1)

    # Підраховуємо сайти
    sites_dir = bench_dir / "sites"
    sites = (
        [d.name for d in sites_dir.iterdir() if d.is_dir() and (d / "grunt.site").exists()]
        if sites_dir.is_dir()
        else []
    )

    # Визначаємо активний сайт для env
    backend_env = {**os.environ, "PYTHONPATH": str(grunt_dir)}
    active_site_dir = None
    if sites:
        # Перевіряємо, чи cwd знаходиться в одному з сайтів
        try:
            cwd = Path.cwd()
            for s in sites:
                sd = sites_dir / s
                if cwd == sd or sd in cwd.parents:
                    active_site_dir = sd
                    break
        except OSError:
            pass
        # Якщо не визначили за cwd і є лише один сайт — беремо його
        if active_site_dir is None and len(sites) == 1:
            active_site_dir = sites_dir / sites[0]

    if active_site_dir is not None:
        env_file = active_site_dir / ".env"
        if env_file.exists():
            backend_env["DOTENV_PATH"] = str(env_file)

    # Output goes through _pump (our own labels, time, noise filter), so mise
    # passes it as is and drops its "$ <script>" echo; the children then write
    # to a pipe, so ask them to keep colours.
    output_env = {"MISE_TASK_OUTPUT": "interleave", "MISE_QUIET": "true", "FORCE_COLOR": "1"}
    backend_env.update(output_env)

    procs: list[subprocess.Popen] = []

    def stop_children():
        # Each child is a session leader (start_new_session), so pgid == pid and
        # stays valid after mise itself exits. Wait for the whole group, not just
        # mise — otherwise uv/taskiq outliving it get orphaned.
        pgids = [p.pid for p in procs]
        for pgid in pgids:
            with contextlib.suppress(ProcessLookupError, OSError):
                killpg(pgid, signal.SIGTERM)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and any(_group_alive(g) for g in pgids):
            for p in procs:
                p.poll()  # reap mise so it does not keep the group "alive" as a zombie
            time.sleep(0.2)
        for pgid in pgids:
            with contextlib.suppress(ProcessLookupError, OSError):
                killpg(pgid, signal.SIGKILL)

    def shutdown(sig=None, frame=None):
        console.print("\n[dim]Зупиняю сервери...[/dim]")
        stop_children()
        sys.exit(0)

    def restart(sig=None, frame=None):
        # `grunt update` asks for it after new runtimes/packages: start over on
        # them in the same terminal - the interpreter, venv and our own code are
        # picked up anew by exec, the pid (and the terminal's job) stay.
        signal.signal(RESTART_SIGNAL, signal.SIG_IGN)  # a second request while stopping
        console.print("\n[dim]Перезапускаю сервери (оновлення)...[/dim]")
        stop_children()
        sys.stdout.flush()
        os.execv(*_restart_argv())

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    # Closed terminal / dropped SSH: children live in their own sessions and
    # would not get the hangup themselves.
    signal.signal(signal.SIGHUP, shutdown)
    signal.signal(RESTART_SIGNAL, restart)

    def suspend(sig=None, frame=None):
        # Ctrl+Z: children live in their own sessions and do not get it - stop
        # them together with us, or `grunt serve` sleeps while they keep running.
        pgids = [p.pid for p in procs]
        for pgid in pgids:
            with contextlib.suppress(OSError):
                killpg(pgid, signal.SIGSTOP)
        console.print("\n[dim]Призупинено (fg — продовжити, Ctrl+C — зупинити)[/dim]")
        signal.signal(signal.SIGTSTP, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTSTP)  # stops here until SIGCONT
        signal.signal(signal.SIGTSTP, suspend)
        for pgid in pgids:
            with contextlib.suppress(OSError):
                killpg(pgid, signal.SIGCONT)

    signal.signal(signal.SIGTSTP, suspend)

    # Free ports / kill leftovers from a previous run
    _stop_old_supervisors(bench_dir)
    if not frontend_only:
        _kill_stale_processes(grunt_dir)
        _kill_port(port)
    if not backend_only:
        _kill_port(5173)

    if not frontend_only:
        if not no_reload:
            reload_dirs = [str(grunt_dir / "grunt")]
            # Also watch all installed app packages (e.g. hrm/hrm, cms/cms, …)
            apps_dir = bench_dir / "apps"
            if apps_dir.is_dir():
                for app_dir in sorted(apps_dir.iterdir()):
                    if app_dir.name == "grunt" or not app_dir.is_dir():
                        continue
                    # Convention: package dir has same name as the app folder
                    pkg_dir = app_dir / app_dir.name
                    if pkg_dir.is_dir():
                        reload_dirs.append(str(pkg_dir))
            reload_flag = (
                "--reload "
                + " ".join(f"--reload-dir {d}" for d in reload_dirs)
                + " --reload-include '*.json'"
            )
        else:
            reload_flag = ""

        backend_env.update(
            {
                "HOST": host,
                "PORT": str(port),
                "RELOAD": reload_flag,
            }
        )

        console.print(
            f"[green]▶[/green] Backend:  http://{host}:{port}  "
            f"[dim](bench, {_sites_label(len(sites))})[/dim]"
        )
        console.print(f"  [dim]API docs: http://localhost:{port}/docs[/dim]")
        for s in sites:
            marker = " ←" if active_site_dir and active_site_dir.name == s else ""
            console.print(f"  [dim]Site:     {s}{marker}[/dim]")
        if not no_reload:
            console.print(f"  [dim]Reload:   {len(reload_dirs)} пакетів[/dim]")

        procs.append(_spawn(grunt_dir, "backend", backend_env))

        # Tasks go to Redis when the site has REDIS_URL — someone has to take them.
        if _redis_configured(backend_env, grunt_dir):
            console.print("[green]▶[/green] Worker:   TaskIQ [dim](Redis)[/dim]")
            procs.append(_spawn(grunt_dir, "worker", backend_env))
        else:
            console.print(
                "  [dim]Worker:   не потрібен (REDIS_URL не задано — задачі в процесі)[/dim]"
            )

    if not backend_only:
        _start_frontend(procs, grunt_dir, {**os.environ, **output_env})

    _wait_for_procs(procs, shutdown)


def _sites_label(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        word = "сайт"
    elif n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        word = "сайти"
    else:
        word = "сайтів"
    return f"{n} {word}"


def _redis_configured(env: dict[str, str], grunt_dir: Path) -> bool:
    """True when the backend will use a Redis broker (REDIS_URL in env or the .env it reads)."""
    if env.get("REDIS_URL"):
        return True
    # Without DOTENV_PATH grunt.config falls back to ".env" in its cwd - grunt_dir.
    dotenv = Path(env.get("DOTENV_PATH") or grunt_dir / ".env")
    if not dotenv.exists():
        return False
    for line in dotenv.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "REDIS_URL" and value.strip().strip("'\""):
            return True
    return False


def _start_frontend(procs: list, grunt_dir: Path, env: dict[str, str]) -> None:
    """Запускає Vite frontend."""
    if not (grunt_dir / "package.json").exists():
        console.print("[yellow]⚠[/yellow]  package.json не знайдено, frontend пропущено")
        return

    console.print("[green]▶[/green] Frontend: http://localhost:5173")
    procs.append(_spawn(grunt_dir, "frontend", env))


_LABEL_COLORS = {"backend": "36", "worker": "35", "frontend": "32"}
_LABEL_WIDTH = max(map(len, _LABEL_COLORS))
_LEVEL_COLORS = {"WARNING": "33", "ERROR": "31", "CRITICAL": "1;31"}
_ANSI = r"(?:\x1b\[[0-9;]*m)*"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# uvicorn: "INFO:     Started server process [526]"
_UVICORN_RE = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):\s+(.*)$")
# stdlib logging default format: "INFO:taskiq.process-manager:Started process ..."
_STDLOG_RE = re.compile(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):[\w.\-]+:(.*)$")
# structlog ISO timestamp (UTC) and vite's "10:25:02 AM" — the line gets our local time instead.
_STRUCTLOG_TS_RE = re.compile(rf"^{_ANSI}\d{{4}}-\d\d-\d\dT[\d:.]+Z?{_ANSI} ")
_VITE_TS_RE = re.compile(rf"^{_ANSI}\d{{1,2}}:\d\d:\d\d [AP]M{_ANSI} ")
# Startup/reload chatter that repeats the banner or says nothing useful.
_NOISE = (
    "Will watch for changes in these directories",
    "Uvicorn running on",
    "Started reloader process",
    "Waiting for application startup.",
    "Waiting for application shutdown.",
    "Application shutdown complete.",
    "Finished server process",
    "Reload on change enabled",
    "Local:   http://localhost:",
)


def _format_line(line: str) -> str | None:
    """Cleaned-up line of a dev process output, or None to drop it."""
    line = line.rstrip()
    plain = _ANSI_RE.sub("", line)
    if not plain.strip() or plain.startswith("> "):  # blank / npm "> vite" echo
        return None
    if any(n in plain for n in _NOISE):
        return None
    m = _UVICORN_RE.match(plain) or _STDLOG_RE.match(plain)
    if m:
        level, msg = m.group(1), m.group(2).strip().removesuffix(" (Press CTRL+C to quit)")
        color = _LEVEL_COLORS.get(level)
        return f"\x1b[{color}m{level}\x1b[0m {msg}" if color else msg
    line = _STRUCTLOG_TS_RE.sub("", line)
    line = _VITE_TS_RE.sub("", line)
    if plain.lstrip().startswith(("VITE", "➜")):
        line = line.lstrip()
    return line


_COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
_output_lock = threading.Lock()


def _pump(proc: subprocess.Popen, label: str, lock: threading.Lock) -> None:
    """Copy a child's output to our stdout, line by line, with time and label."""
    color = _LABEL_COLORS.get(label, "0")
    prefix = f"\x1b[{color}m{label:<{_LABEL_WIDTH}}\x1b[0m \x1b[2m│\x1b[0m "
    for raw in iter(proc.stdout.readline, b""):
        line = _format_line(raw.decode(errors="replace"))
        if line is None:
            continue
        stamp = datetime.now().strftime("%H:%M:%S")
        out = f"\x1b[2m{stamp}\x1b[0m {prefix}{line}"
        if not _COLOR:
            out = _ANSI_RE.sub("", out)
        with lock:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()


def _spawn(grunt_dir: Path, task: str, env: dict[str, str]) -> subprocess.Popen:
    """Run a mise task with its output piped through _pump."""
    proc = run_mise_popen(
        grunt_dir,
        task,
        env=env,
        config_file=grunt_dir / "mise.toml",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    threading.Thread(target=_pump, args=(proc, task, _output_lock), daemon=True).start()
    return proc


def _wait_for_procs(procs: list, shutdown) -> None:
    """Чекає на завершення процесів."""
    if not procs:
        console.print("[red]Нічого не запущено[/red]")
        return

    console.print()
    console.print("[dim]Ctrl+C для зупинки[/dim]")

    try:
        while True:
            for p in procs:
                if p.poll() is not None:
                    console.print(f"[red]Процес завершився з кодом {p.returncode}[/red]")
                    shutdown()
            time.sleep(0.5)
    except KeyboardInterrupt:
        shutdown()
