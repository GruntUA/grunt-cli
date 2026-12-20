"""Спільні утиліти для CLI команд."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape

console = Console()

GRUNT_REPO_URL = "https://github.com/GruntUA/Grunt.git"
DEFAULT_API = "http://localhost:8000"
NODE_LTS_VERSION = "22.14.0"

_LOCAL_HOSTS = {"localhost", "127.0.0.1"}

# `grunt update -v`: показувати повний вивід підпроцесів замість стислого.
VERBOSE = False

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# structlog-рядок: "<час> [warning  ] event.name   [logger] key=value ..."
_LOG_LINE = re.compile(r"\[\s*(warning|error|critical)\s*\]\s+(\S+)\s+(?:\[[^\]]*\]\s*)?(.*)")
# Попередження, які щоразу однакові й нічого не означають для оновлення.
_NOISE_EVENTS = {"tasks.broker_initialized"}
_FAIL_TAIL = 25


def _notable(output: str) -> list[str]:
    """warning/error рядки structlog зі стислого виводу, без дублікатів."""
    seen: list[str] = []
    for raw in output.splitlines():
        m = _LOG_LINE.search(_ANSI.sub("", raw))
        if not m or m.group(2) in _NOISE_EVENTS:
            continue
        mark = "[yellow]⚠[/yellow]" if m.group(1) == "warning" else "[red]✗[/red]"
        line = f"    {mark} {escape(m.group(2))} [dim]{escape(m.group(3).strip())}[/dim]"
        if line not in seen:
            seen.append(line)
    return seen


def run_streamed(
    cmd: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    status: str = "",
    live: re.Pattern[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Запускає команду, збираючи її stdout+stderr, поки крутиться спінер *status*.

    З *live* — останній рядок виводу, що йому відповідає (стадія: «[3/4] DocType
    tables…», «Стиснення бази даних (1/2)»), показується в спінері поруч зі
    *status*: видно, що відбувається, а не лише що щось триває.
    """
    title = f"[dim]{status}[/dim]" if status else ""
    if live is None:  # nothing to show while it runs: read it all at the end
        with console.status(title, spinner="dots"):
            return subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                check=False,
            )
    lines: list[str] = []
    with console.status(title, spinner="dots") as spinner:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env={**(env if env is not None else os.environ), "PYTHONUNBUFFERED": "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                lines.append(line)
                if live and (stage := _ANSI.sub("", line).strip()) and live.search(stage):
                    spinner.update(f"[dim]{escape(status)} {escape(stage)}[/dim]")
        except BaseException:
            # Ctrl+C (or any error) here: don't leave the child running on its
            # own - stop and reap it, as subprocess.run does.
            proc.kill()
            proc.wait()
            raise
        finally:
            proc.stdout.close()
        code = proc.wait()
    return subprocess.CompletedProcess(cmd, code, "".join(lines))


def run_captured(
    cmd: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    status: str = "",
    live: re.Pattern[str] | None = None,
    keep: re.Pattern[str] | None = None,
) -> int:
    """Запускає команду без потоку її виводу в термінал; повертає exit code.

    Успіх — показує лише warning/error рядки логів і рядки, що відповідають
    *keep* (напр. «hrm: 0.5.0 → 0.6.0»). Помилка — хвіст виводу, щоб було
    видно причину. *live* — див. :func:`run_streamed`. З ``VERBOSE`` —
    звичайний наскрізний вивід.
    """
    cwd_str = str(cwd) if cwd else None
    if VERBOSE:
        return subprocess.run(cmd, cwd=cwd_str, env=env, check=False).returncode

    result = run_streamed(cmd, cwd=cwd, env=env, status=status, live=live)
    output = result.stdout or ""
    if result.returncode != 0:
        lines = [_ANSI.sub("", ln) for ln in output.rstrip().splitlines()][-_FAIL_TAIL:]
        for ln in lines:
            console.print("    " + ln, style="dim", markup=False, highlight=False)
    else:
        for line in _notable(output)[:15]:
            console.print(line, highlight=False)
        if keep:
            for raw in output.splitlines():
                if keep.search(line := _ANSI.sub("", raw).strip()):
                    console.print(f"    [cyan]{escape(line)}[/cyan]", highlight=False)
    return result.returncode


# ---------------------------------------------------------------------------
# Site / Bench discovery
# ---------------------------------------------------------------------------


def get_site_dir() -> Path | None:
    """Повертає директорію поточного Grunt-сайту.
    Шукає grunt.site у поточній директорії та батьківських.
    """
    cwd = Path.cwd()
    for parent in [cwd, *cwd.parents]:
        if (parent / "grunt.site").exists():
            return parent
    return None


def get_bench_dir() -> Path | None:
    """Повертає кореневу директорію bench (де є і apps/, і sites/)."""
    cwd = Path.cwd()
    for parent in [cwd, *cwd.parents]:
        if (parent / "apps").is_dir() and (parent / "sites").is_dir():
            return parent
    # Якщо ми в папці сайту, bench — це прабатько
    site = get_site_dir()
    if site and site.parent.name == "sites":
        bench = site.parent.parent
        if (bench / "apps").is_dir():
            return bench
    return None


def get_apps_dir() -> Path:
    """Повертає директорію додатків поточного bench."""
    bench = get_bench_dir()
    if bench:
        return bench / "apps"
    raise SystemExit("[red]✗[/red] Bench не знайдено. Запустіть в папці проекту.")


def get_current_site() -> Path | None:
    """Повертає директорію активного сайту (з currentsite.txt або поточної папки)."""
    bench = get_bench_dir()
    if bench:
        current_file = bench / "sites" / "currentsite.txt"
        if current_file.exists():
            name = current_file.read_text().strip()
            if name:
                site_path = bench / "sites" / name
                if (site_path / "grunt.site").exists():
                    return site_path

    # Якщо нема в файлі — повертаємо поточну папку (якщо це сайт)
    return get_site_dir()


# ---------------------------------------------------------------------------
# API / Auth helpers
# ---------------------------------------------------------------------------


def resolve_site_api(site: str) -> str:
    """Перетворює ідентифікатор сайту на базовий API URL.

    Приклади:
        localhost          → http://localhost:8000
        localhost:9000     → http://localhost:9000
        dev.itmlt.win      → https://dev.itmlt.win
        http://myhost:8080 → http://myhost:8080
    """
    if "://" in site:
        return site.rstrip("/")

    host = site.split(":")[0]
    if host in _LOCAL_HOSTS:
        port = site.split(":")[1] if ":" in site else "8000"
        return f"http://localhost:{port}"

    return f"https://{site.rstrip('/')}"


def token_file() -> Path:
    return Path.home() / ".grunt_token"


def get_token() -> str | None:
    tf = token_file()
    return tf.read_text().strip() if tf.exists() else None


def write_private(path: Path, text: str) -> None:
    """Write *text* to *path* readable by the owner alone (0600) - a site .env
    holds its signing key, password pepper and DB credentials."""
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(text)


def save_token(token: str) -> None:
    write_private(token_file(), token)


def auth_headers() -> dict[str, str]:
    token = get_token()
    if not token:
        console.print("[red]✗[/red] Не авторизовано. Запусти: [cyan]grunt auth login[/cyan]")
        raise SystemExit(1)
    return {"Authorization": f"Bearer {token}"}


def optional_auth_headers() -> dict[str, str]:
    """Повертає Authorization header якщо є збережений токен, інакше порожній dict."""
    token = get_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


FRAMEWORK_CLI_MODULE = "grunt.cli.main"


def framework_cli_cmd(venv_python: Path | str) -> list[str]:
    """Команда запуску CLI фреймворку через Python його venv.

    Фреймворк не ставить власний скрипт ``grunt`` (щоб не конфліктувати з grunt-cli),
    тому викликаємо його як модуль: ``python -m grunt.cli.main``.
    """
    return [str(venv_python), "-m", FRAMEWORK_CLI_MODULE]


def get_venv_grunt() -> list[str] | None:
    """Повертає команду запуску backend grunt CLI з .venv, або None якщо не знайдено."""
    venv_python = get_venv_python()
    return framework_cli_cmd(venv_python) if venv_python else None


def get_dotenv_path() -> str | None:
    """Повертає шлях до .env активного сайту, або None."""
    site_dir = get_current_site()
    if site_dir is None:
        return None
    env_file = site_dir / ".env"
    return str(env_file) if env_file.exists() else None


def get_current_site_name() -> str | None:
    """Повертає ім'я активного сайту (наприклад 'dev2.itmlt.win'), або None."""
    site_dir = get_current_site()
    return site_dir.name if site_dir is not None else None


def venv_delegate(
    *args: str,
    site: str | None = None,
    quiet: bool = False,
    status: str = "",
    live: re.Pattern[str] | None = None,
    keep: re.Pattern[str] | None = None,
) -> int:
    """Делегує команду до backend venv grunt CLI і повертає exit code.

    Виводить output прямо в термінал; з *quiet* — лише попередження/помилки.
    Повертає -1 якщо backend CLI не знайдено.
    """
    grunt_bin = get_venv_grunt()
    if not grunt_bin:
        return -1

    bench = get_bench_dir()
    grunt_dir = str(bench / "apps" / "grunt") if bench else None
    env = {**os.environ}
    dotenv = get_dotenv_path()
    if dotenv:
        env["DOTENV_PATH"] = dotenv

    cmd = [*grunt_bin, *args]
    site_name = site or get_current_site_name()
    if site_name:
        cmd.extend(["--site", site_name])

    if quiet:
        return run_captured(
            cmd, cwd=grunt_dir or os.getcwd(), env=env, status=status, live=live, keep=keep
        )
    result = subprocess.run(cmd, cwd=grunt_dir or os.getcwd(), env=env)
    return result.returncode


def get_venv_python() -> str | None:
    """Повертає шлях до Python у .venv проекту, або None якщо не знайдено."""
    bench_dir = get_bench_dir()
    if bench_dir is None:
        return None
    venv_python = bench_dir / "apps" / "grunt" / ".venv" / "bin" / "python"
    return str(venv_python) if venv_python.exists() else None


# ---------------------------------------------------------------------------
# Dependency installation helpers
# ---------------------------------------------------------------------------


def get_mise_bin() -> str | None:
    """Знаходить шлях до mise."""
    mise_bin = shutil.which("mise")
    if not mise_bin:
        # Спроба знайти в стандартному місці
        candidates = [
            Path.home() / ".local/bin/mise",
            Path.home() / ".cargo/bin/mise",
            Path.home() / ".local/share/mise/bin/mise",
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return mise_bin


def run_mise(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    config_file: Path | None = None,
    quiet: bool = False,
    status: str = "",
) -> bool:
    """Виконує команду mise у вказаній директорії (блокує).

    *quiet* — вивід не в термінал, лише попередження/помилки (див. ``run_captured``).
    """
    mise_bin = get_mise_bin()
    if not mise_bin:
        console.print("[red]✗[/red] [bold]mise[/bold] не знайдено. Встановіть його для роботи.")
        return False

    # Trust
    trust_cmd = [str(mise_bin), "trust"]
    if config_file:
        trust_cmd.append(str(config_file))
    subprocess.run(trust_cmd, cwd=str(cwd), capture_output=True)

    cmd = [str(mise_bin)]
    if args and args[0] in {
        "setup",
        "test",
        "lint",
        "fmt",
        "build",
        "db:migrate",
        "serve",
        "dev",
        "bootstrap",
        "backend",
        "frontend",
        "worker",
    }:
        cmd.extend(["run"])
    cmd.extend(args)

    # Без MISE_CONFIG_FILE: mise і так бере mise.toml з cwd, а з цією змінною
    # mise 2026.10+ запускає задачі в $HOME (npm шукав ~/package.json).
    final_env = {**os.environ, **(env or {})}
    final_env.pop("MISE_CONFIG_FILE", None)

    if quiet:
        return run_captured(cmd, cwd=cwd, env=final_env, status=status) == 0
    result = subprocess.run(cmd, cwd=str(cwd), env=final_env)
    return result.returncode == 0


def run_mise_popen(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    config_file: Path | None = None,
    **kwargs,
) -> subprocess.Popen:
    """Запускає команду mise у вказаній директорії (не блокує)."""
    mise_bin = get_mise_bin() or "mise"

    # Trust
    trust_cmd = [str(mise_bin), "trust"]
    if config_file:
        trust_cmd.append(str(config_file))
    subprocess.run(trust_cmd, cwd=str(cwd), capture_output=True)

    cmd = [str(mise_bin)]
    if args and args[0] in {
        "setup",
        "test",
        "lint",
        "fmt",
        "build",
        "db:migrate",
        "serve",
        "dev",
        "bootstrap",
        "backend",
        "frontend",
        "worker",
    }:
        cmd.extend(["run"])
    cmd.extend(args)

    # Без MISE_CONFIG_FILE: mise і так бере mise.toml з cwd, а з цією змінною
    # mise 2026.10+ запускає задачі в $HOME (npm шукав ~/package.json).
    final_env = {**os.environ, **(env or {})}
    final_env.pop("MISE_CONFIG_FILE", None)

    kwargs.setdefault("start_new_session", True)
    return subprocess.Popen(cmd, cwd=str(cwd), env=final_env, **kwargs)


def clone_grunt(target_dir: Path, repo: str = GRUNT_REPO_URL, branch: str = "master") -> Path:
    """Клонує Grunt framework в target_dir/grunt. Повертає шлях до grunt."""
    console.print(f"[dim]Клоную Grunt framework з {repo}...[/dim]")
    if not git_clone(repo, target_dir, dest="grunt", branch=branch):
        console.print("[red]✗[/red] Не вдалося клонувати репозиторій")
        raise SystemExit(1)
    console.print("[green]✓[/green] Grunt framework клоновано")
    return target_dir / "grunt"


# Що пише git, коли https-репозиторій приватний, а доступу немає (GitHub на
# приватний репо без прав відповідає так само, як на неіснуючий).
_GIT_AUTH_ERRORS = (
    "repository not found",
    "authentication failed",
    "could not read username",
    "terminal prompts disabled",
    "403",
)


def git_clone(repo: str, cwd: Path, *, dest: str | None = None, branch: str | None = None) -> bool:
    """``git clone --depth 1``; для приватного https-репо на GitHub пропонує ввести токен.

    Токен зберігається через git credential helper окремо для цього репозиторію
    (``credential.useHttpPath``), тож ``git pull`` / ``grunt update`` потім теж
    працюють, а репозиторії різних власників можуть мати різні токени.
    """
    if shutil.which("git") is None:
        console.print("[red]✗[/red] [bold]git[/bold] не знайдено. Встановіть його.")
        raise SystemExit(1)

    cmd = ["git", "clone", "--depth", "1"]
    if branch:
        cmd += ["--branch", branch]
    cmd.append(repo)
    if dest:
        cmd.append(dest)
    # Без інтерактивного запиту логіна від git — токен питаємо самі.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    github_path = github_repo_path(repo)

    for attempt in range(2):
        result = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)
        if result.returncode == 0:
            return True
        stderr = result.stderr.strip()
        is_auth_error = any(marker in stderr.lower() for marker in _GIT_AUTH_ERRORS)
        can_ask = attempt == 0 and is_auth_error and sys.stdin.isatty()
        if not (can_ask and github_path):
            if stderr:
                console.print(f"[dim]{stderr}[/dim]")
            if is_auth_error and github_path:
                console.print(
                    "[yellow]![/yellow] Репозиторій приватний або не існує. Перевірте адресу "
                    "і доступ токена (Contents: Read-only саме на цей репозиторій)."
                )
            return False
        if not ask_github_token(github_path):
            return False
    return False


def github_repo_path(repo: str) -> str | None:
    """``owner/name`` для https-адреси GitHub, інакше None (ssh, інші хости)."""
    from urllib.parse import urlparse  # noqa: PLC0415

    url = urlparse(repo)
    if url.scheme != "https" or url.hostname != "github.com":
        return None
    return url.path.strip("/") or None


def ask_github_token(path: str) -> bool:
    """Питає токен GitHub для ``owner/name`` і зберігає його для git. False — відмова."""
    import click  # noqa: PLC0415

    owner, name = path.split("/")[0], path.split("/")[-1].removesuffix(".git")
    console.print()
    console.print(
        f"[yellow]![/yellow] Немає доступу до [bold]github.com/{path}[/bold] — "
        "репозиторій приватний (або адреса неправильна)."
    )
    console.print(
        "  Створіть токен: [cyan]https://github.com/settings/personal-access-tokens/new[/cyan]\n"
        f"  Resource owner: [bold]{owner}[/bold] → Only select repositories → [bold]{name}[/bold]\n"
        "  → Permissions: Contents [bold]Read-only[/bold]."
    )
    token = click.prompt(
        "  Токен (Enter — пропустити)", default="", hide_input=True, show_default=False
    ).strip()
    if not token:
        return False

    # Токен — окремо для кожного репозиторію, а не на весь github.com.
    subprocess.run(
        ["git", "config", "--global", "credential.https://github.com.useHttpPath", "true"],
        check=False,
    )
    helper = subprocess.run(
        ["git", "config", "--global", "credential.helper"], capture_output=True, text=True
    ).stdout.strip()
    if not helper:
        subprocess.run(["git", "config", "--global", "credential.helper", "store"], check=False)
        console.print("  [dim]Токени зберігаються у ~/.git-credentials[/dim]")

    # git шукає облікові дані за шляхом з URL як він є (з .git чи без).
    credential = f"protocol=https\nhost=github.com\npath={path}\nusername=x-access-token\n"
    subprocess.run(["git", "credential", "reject"], input=credential + "\n", text=True, check=False)
    subprocess.run(
        ["git", "credential", "approve"],
        input=f"{credential}password={token}\n\n",
        text=True,
        check=False,
    )
    console.print("  [dim]Повторюю клонування...[/dim]")
    return True


def find_uv() -> str | None:
    """Знаходить шлях до uv."""
    uv_bin = shutil.which("uv")
    if not uv_bin:
        # Спроба знайти в стандартному місці
        candidates = [
            Path.home() / ".local/bin/uv",
            Path.home() / ".cargo/bin/uv",
            Path.home() / ".local/share/mise/shims/uv",
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return uv_bin


def _group_path(ctx: click.Context) -> list[str]:
    """Шлях групи без кореня: [] для `grunt`, ["app"] для `grunt app`."""
    prefix: list[str] = []
    node: click.Context | None = ctx
    while node is not None and node.parent is not None:
        prefix.insert(0, node.info_name or "")
        node = node.parent
    return prefix


_LIST_COMMANDS_SCRIPT = """
import sys
import click
from grunt.cli.main import cli
ctx = click.Context(cli, info_name="grunt")
group = cli
for name in sys.argv[1:]:
    group = group.get_command(ctx, name) if isinstance(group, click.Group) else None
if isinstance(group, click.Group):
    for name in group.list_commands(ctx):
        cmd = group.get_command(ctx, name)
        if cmd is not None and not cmd.hidden:
            print(name + "\\t" + cmd.get_short_help_str(limit=60))
"""


def _framework_commands(prefix: list[str]) -> list[tuple[str, str]]:
    """Команди CLI фреймворку для групи ``prefix`` — лише для help (імпорт фреймворку ~1 с)."""
    venv_python = get_venv_python()
    if venv_python is None:
        return []
    try:
        result = subprocess.run(
            [venv_python, "-c", _LIST_COMMANDS_SCRIPT, *prefix],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, **({"DOTENV_PATH": d} if (d := get_dotenv_path()) else {})},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    return [
        (name, help_)
        for name, _, help_ in (line.partition("\t") for line in result.stdout.splitlines())
        if name
    ]


class FrameworkGroup(click.Group):
    """Підкоманди, яких немає в grunt-cli, передає CLI фреймворку проєкту
    (``apps/grunt/.venv/bin/grunt``) під тим самим шляхом: ``grunt data export``,
    ``grunt app remove`` тощо."""

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        command = super().get_command(ctx, cmd_name)
        if command is not None:
            return command
        framework_cli = get_venv_grunt()
        if framework_cli is None:
            return None

        prefix = _group_path(ctx)

        @click.command(
            cmd_name,
            add_help_option=False,
            context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
        )
        @click.argument("args", nargs=-1, type=click.UNPROCESSED)
        def _framework_command(args: tuple[str, ...]) -> None:
            env = {**os.environ}
            if dotenv := get_dotenv_path():
                env["DOTENV_PATH"] = dotenv
            result = subprocess.run([*framework_cli, *prefix, cmd_name, *args], env=env)
            raise SystemExit(result.returncode)

        return _framework_command

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # Click 8.2+ на `grunt` без аргументів показує help і виходить з кодом 2
        if not args and self.no_args_is_help and not ctx.resilient_parsing:
            click.echo(ctx.get_help(), color=ctx.color)
            ctx.exit(0)
        return super().parse_args(ctx, args)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        super().format_commands(ctx, formatter)
        own = set(self.list_commands(ctx))
        rows = [(n, h) for n, h in _framework_commands(_group_path(ctx)) if n not in own]
        if rows:
            with formatter.section("Команди фреймворку"):
                formatter.write_dl(rows)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as e:
            if get_venv_grunt() is not None:
                raise
            # Поза bench невідома команда — найчастіше команда фреймворку
            raise click.UsageError(
                f"{e.message}\nКоманди фреймворку (migrate, db, site, doctype, users…) "
                "доступні в папці bench-проєкту (потрібен apps/grunt/.venv).",
                ctx,
            ) from e
