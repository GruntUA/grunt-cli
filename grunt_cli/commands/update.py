"""grunt update — оновлення CLI, фреймворку та додатків через git."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import click
from rich.markup import escape

from grunt_cli import helpers, versions
from grunt_cli.commands.restart import installed_units, restart_units
from grunt_cli.helpers import (
    FRAMEWORK_CLI_MODULE,
    ask_github_token,
    console,
    find_uv,
    get_bench_dir,
    get_current_site,
    get_mise_bin,
    get_site_dir,
    github_repo_path,
    run_captured,
    run_mise,
    run_streamed,
    venv_delegate,
)

# Реліз = анотований тег vX.Y.Z (`grunt release` у фреймворку). Пре-релізи
# (v1.2.0-rc1) на прод не ставимо.
_RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

_TAG_FETCH = ("--tags", "--force")
# (репозиторій, аргументи fetch), уже стягнуті наперед у цьому запуску (_prefetch).
_prefetched: set[tuple[Path, tuple[str, ...]]] = set()


def _git(path: Path, *args: str, env: dict[str, str] | None = None):
    return subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True, env=env)


def _short_head(path: Path) -> str:
    return _git(path, "rev-parse", "--short", "HEAD").stdout.strip()


def _git_fetch(path: Path, label: str, *args: str) -> bool:
    """``git fetch`` з одним повтором після запиту токена GitHub."""
    # Без інтерактивного запиту логіна від git — токен питаємо самі.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    remote = _git(path, "remote", "get-url", "origin").stdout.strip()
    github_path = github_repo_path(remote)

    def fetch() -> tuple[subprocess.CompletedProcess[str], bool]:
        result = _git(path, "fetch", *args, env=env)
        auth_error = result.returncode != 0 and any(
            marker in result.stderr.lower()
            for marker in ("could not read username", "authentication failed", "not found")
        )
        return result, auth_error

    result, auth_error = fetch()
    if auth_error and github_path and sys.stdin.isatty() and ask_github_token(github_path):
        result, auth_error = fetch()

    if result.returncode == 0:
        return True
    if auth_error:
        console.print(f"  [yellow]⚠[/yellow]  {label}: немає доступу до {remote}")
        console.print(
            "    [dim]Запустіть grunt update у терміналі — він запитає токен GitHub[/dim]"
        )
    else:
        console.print(f"  [red]✗[/red] {label}: помилка оновлення з git")
        stderr = (result.stderr or result.stdout).strip()
        if stderr:
            console.print(f"    [dim]{stderr}[/dim]")
    return False


def _git_pull(path: Path, label: str) -> bool:
    """Виконує git fetch + rebase у вказаній директорії. Повертає True якщо успішно."""
    if not (path / ".git").exists():
        console.print(f"  [yellow]⚠[/yellow]  {label}: не є git-репозиторієм, пропускаю")
        return False

    branch_result = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else "?"
    old_hash = _short_head(path)
    old_version = versions.project_version(path)

    console.print(f"  [dim]Оновлюю {label} ({branch})...[/dim]")

    # fetch + rebase на @{upstream} замість git pull: pull бере ціль з
    # .git/FETCH_HEAD, а паралельний fetch (напр. autofetch у VS Code) дописує
    # туди дублікат — і pull падає з "Cannot rebase onto multiple branches".
    if (path, ()) not in _prefetched and not _git_fetch(path, label):
        return False
    result = _git(path, "rebase", "--autostash", "@{upstream}")
    if result.returncode != 0:
        if any((path / ".git" / d).exists() for d in ("rebase-merge", "rebase-apply")):
            # Конфлікт — повертаємо репозиторій у стан до оновлення.
            _git(path, "rebase", "--abort")
        console.print(f"  [red]✗[/red] {label}: помилка оновлення з git")
        stderr = (result.stderr or result.stdout).strip()
        if stderr:
            console.print(f"    [dim]{stderr}[/dim]")
        return False

    _report_change(path, label, old_hash, _short_head(path), old_version=old_version)
    return True


def release_tags(path: Path) -> list[str]:
    """Реліз-теги репозиторію, від найновішого."""
    found = {}
    for tag in _git(path, "tag", "--list", "v[0-9]*").stdout.split():
        if m := _RELEASE_TAG.match(tag):
            found[tag] = tuple(int(n) for n in m.groups())
    return sorted(found, key=found.__getitem__, reverse=True)


def _current_tag(path: Path) -> str | None:
    """Реліз-тег, на якому стоїть HEAD (відʼєднаний), або None."""
    if _git(path, "symbolic-ref", "-q", "HEAD").returncode == 0:
        return None  # на гілці
    tags = _git(path, "tag", "--points-at", "HEAD").stdout.split()
    found = [t for t in tags if _RELEASE_TAG.match(t)]
    return found[0] if found else None


def _lost_migrations(path: Path, target: str) -> list[str]:
    """Міграції БД, які є в поточному коді, але відсутні в ``target``.

    Якщо такі є, база вже пройшла міграцію, про яку старий код нічого не знає.
    Відкат коду тут не допоможе, потрібне відновлення бекапу.
    """
    out = _git(
        path,
        "diff",
        "--name-only",
        "--diff-filter=D",
        "HEAD",
        target,
        "--",
        ":(glob)**/migrations/versions/*.py",
    ).stdout
    return sorted(Path(line).stem for line in out.split())


def _git_checkout_tag(path: Path, label: str, tag: str | None, force: bool = False) -> bool:
    """Поставити репозиторій на реліз ``tag`` (None — найновіший)."""
    if not (path / ".git").exists():
        console.print(f"  [yellow]⚠[/yellow]  {label}: не є git-репозиторієм, пропускаю")
        return False
    console.print(f"  [dim]Оновлюю {label} (релізи)...[/dim]")
    if (path, _TAG_FETCH) not in _prefetched and not _git_fetch(path, label, *_TAG_FETCH):
        return False

    tags = release_tags(path)
    target = tag or (tags[0] if tags else None)
    if target is None or target not in tags:
        console.print(f"  [red]✗[/red] {label}: немає релізу {target or '(жодного тегу vX.Y.Z)'}")
        return False

    current = _current_tag(path)
    if current == target:
        console.print(f"  [green]✓[/green] {label}: вже на {target}")
        return True
    # Локальні правки на проді не відкладаємо мовчки (як autostash у гілці).
    if _git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        console.print(f"  [red]✗[/red] {label}: є незакомічені зміни — реліз не встановлено")
        return False

    lost = _lost_migrations(path, target)
    if lost and not force:
        console.print(
            f"  [red]✗[/red] {label}: у {target} немає міграцій БД, які вже застосовано: "
            + ", ".join(lost)
        )
        console.print(
            "    [dim]Старий код не працюватиме з такою базою. Спершу відновіть бекап,"
            " зроблений до оновлення (grunt db restore), потім повторіть з --force[/dim]"
        )
        return False

    old_hash = _short_head(path)
    old_version = versions.project_version(path)
    result = _git(path, "checkout", "-q", "--detach", target)
    if result.returncode != 0:
        console.print(f"  [red]✗[/red] {label}: не вдалося перейти на {target}")
        console.print(f"    [dim]{(result.stderr or result.stdout).strip()}[/dim]")
        return False

    # З гілки на реліз: версія з pyproject і коміт, а не голий хеш.
    was = current or (f"{old_version} ({old_hash})" if old_version else old_hash)
    console.print(f"  [green]✓[/green] {label}: {was} → {target}")
    if lost:
        console.print(
            "    [yellow]Відкат повз міграції БД: " + ", ".join(lost) + " (--force)[/yellow]"
        )
    _report_change(path, label, old_hash, _short_head(path), quiet=True)
    return True


def _switch_to_branch(path: Path, label: str) -> bool:
    """Повернути відʼєднаний HEAD (після релізу) на гілку origin/HEAD."""
    if _git(path, "symbolic-ref", "-q", "HEAD").returncode == 0:
        return True
    ref = _git(path, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    branch = ref.removeprefix("origin/") or "master"
    result = _git(path, "checkout", "-q", branch)
    if result.returncode != 0:
        console.print(f"  [red]✗[/red] {label}: не вдалося перейти на гілку {branch}")
        return False
    console.print(f"  [dim]{label}: повернуто на гілку {branch}[/dim]")
    return True


def _update_repo(
    path: Path,
    label: str,
    *,
    tag: str | None,
    branch: bool,
    production: bool,
    force: bool = False,
) -> bool:
    """Оновити репозиторій: на реліз-тег або на голову гілки.

    \b
    --branch          → гілка
    --tag [vX.Y.Z]    → реліз (без значення — найновіший)
    HEAD уже на тезі  → найновіший реліз
    прод і є релізи   → найновіший реліз
    інакше            → гілка (розробка; репо без тегів)
    """
    if branch:
        return _switch_to_branch(path, label) and _git_pull(path, label)
    if _wants_release(path, tag=tag, branch=branch, production=production):
        return _git_checkout_tag(path, label, None if tag in (None, "latest") else tag, force)
    return _git_pull(path, label)


def _wants_release(path: Path, *, tag: str | None, branch: bool, production: bool) -> bool:
    """Чи _update_repo поставить репозиторій на реліз-тег (а не на гілку)."""
    if branch:
        return False
    has_git = (path / ".git").exists()
    return tag is not None or (
        has_git and bool(_current_tag(path) or (production and release_tags(path)))
    )


def _prefetch(repos: list[tuple[Path, tuple[str, ...]]]) -> None:
    """``git fetch`` усіх репозиторіїв разом — час іде на мережу, а не на git.

    Без запиту токена: що не вдалося стягнути тут, ще раз стягне _git_fetch
    у _update_repo — уже з повтором після токена і зрозумілим повідомленням.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

    def fetch(item: tuple[Path, tuple[str, ...]]) -> bool:
        path, args = item
        return _git(path, "fetch", *args, env=env).returncode == 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        for item, ok in zip(repos, pool.map(fetch, repos), strict=True):
            if ok:
                _prefetched.add(item)


def _report_change(
    path: Path,
    label: str,
    old_hash: str,
    new_hash: str,
    quiet: bool = False,
    old_version: str | None = None,
) -> None:
    """Рядок «що змінилось» з версіями (pyproject/package.json) і комітами + diff --stat.

    \b
    grunt: оновлено 0.28.0 → 0.29.0 (a1b2c3d → e4f5a6b)
    grunt: оновлено 0.28.0 (a1b2c3d → e4f5a6b)        версія та сама — нові коміти
    grunt: вже актуальний 0.28.0 (a1b2c3d)
    """
    new_version = versions.project_version(path)
    if old_hash == new_hash:
        if not quiet:
            at = f"{new_version} ({old_hash})" if new_version else old_hash
            console.print(f"  [green]✓[/green] {label}: вже актуальний {at}")
        return
    if not quiet:
        if old_version and new_version and old_version != new_version:
            what = f"{old_version} → {new_version} ({old_hash} → {new_hash})"
        elif new_version:
            what = f"{new_version} ({old_hash} → {new_hash})"
        else:
            what = f"{old_hash} → {new_hash}"
        console.print(f"  [green]✓[/green] {label}: оновлено {what}")

    # Відображення статистики змін
    diff_result = _git(path, "diff", "--stat", f"{old_hash}..{new_hash}")
    stats = diff_result.stdout.strip() if diff_result.returncode == 0 else ""
    for line in stats.splitlines():
        line = line.strip()
        if "changed" in line and ("insertion" in line or "deletion" in line):
            # Підсвічуємо підсумок: (+) зеленим, (-) червоним
            line = line.replace("(+)", "[green](+)[/green]")
            line = line.replace("(-)", "[red](-)[/red]")
            console.print(f"    [cyan]{line}[/cyan]")
        else:
            # Підсвічуємо гістограму: + зеленим, - червоним
            if "|" in line:
                path_part, stats_part = line.rsplit("|", 1)
                stats_part = re.sub(r"(\++)", r"[green]\1[/green]", stats_part)
                stats_part = re.sub(r"(-+)", r"[red]\1[/red]", stats_part)
                line = f"{path_part}|{stats_part}"
            console.print(f"    [dim]{line}[/dim]")


# npm без package-lock.json: не читає і не переписує його (він під git).
_NPM_NO_LOCK_ENV = {"npm_config_package_lock": "false"}
_NPM_DEP_KEYS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def _package_lock_stale(path: Path) -> bool:
    """package-lock.json не відповідає package.json.

    Буває, коли в апстрімі підняли версії в package.json, а lock не
    перегенерували: npm install тоді падає з ERESOLVE на точних peer-версіях.
    """
    import json  # noqa: PLC0415

    try:
        pkg = json.loads((path / "package.json").read_text())
        lock = json.loads((path / "package-lock.json").read_text())
    except (OSError, ValueError):
        return False
    root = lock.get("packages", {}).get("", {})
    return any(pkg.get(k, {}) != root.get(k, {}) for k in _NPM_DEP_KEYS)


def _warn_stale_lock(label: str) -> None:
    console.print(
        f"  [yellow]⚠[/yellow]  {label}: package-lock.json не синхронізований з package.json"
        " — npm встановлює пакети без нього"
    )


def _install_deps(path: Path, label: str) -> bool | None:
    """Встановлює залежності через mise.

    True — відпрацювала задача ``deps``, False — вона впала, None — її немає.
    """
    run_mise(path, "install", quiet=True, status=f"Оновлюю рантайми для {label}...")

    mise_toml = path / "mise.toml"
    if mise_toml.exists():
        import tomllib  # noqa: PLC0415

        with mise_toml.open("rb") as f:
            tasks = tomllib.load(f).get("tasks", {})
        if "deps" in tasks:
            # deps-задача сама викликає npm install — із застарілим lock вона б упала.
            env = None
            if _package_lock_stale(path):
                _warn_stale_lock(label)
                env = _NPM_NO_LOCK_ENV
            status = f"Встановлюю пакети для {label} (mise run deps)..."
            if run_mise(path, "run", "deps", env=env, quiet=True, status=status):
                console.print(f"  [green]✓[/green] Пакети {label} встановлені")
                return True
            console.print(
                f"  [yellow]⚠[/yellow]  Пакети {label}: mise run deps завершився з помилкою"
            )
            return False
    return None


# rclone, який фреймворк сам завантажує, коли на сервері його немає
# (grunt.storage.cloud.rclone.INSTALL_DIR).
_MANAGED_RCLONE = (
    Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "grunt/bin/rclone"
)


def _runtime_dir() -> Path | None:
    """Директорія з mise.toml, де описані рантайми проєкту."""
    bench = get_bench_dir()
    if bench and (bench / "apps" / "grunt" / "mise.toml").exists():
        return bench / "apps" / "grunt"
    site = get_site_dir()
    if site and (site / "mise.toml").exists():
        return site
    return None


def _step(
    cmd: list[str],
    label: str,
    cwd: Path | None = None,
    quiet: bool = False,
    version: list[str] | None = None,
) -> bool:
    """Один крок оновлення рантаймів: ✓ або ⚠ з останнім рядком помилки.

    З *version* (команда, що друкує версію) рядок успіху каже, з якої версії
    на яку: ``✓ mise 2026.11.1 → 2026.12.0`` або ``✓ mise: вже 2026.12.0``.
    """
    before = versions.tool_version(version) if version else None
    result = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=quiet, text=True, check=False
    )
    if result.returncode == 0:
        if version:
            label = versions.step_line(label, before, versions.tool_version(version))
        console.print(f"  [green]✓[/green] {label}")
        return True
    console.print(f"  [yellow]⚠[/yellow]  {label}: завершилось з помилкою")
    if quiet and (lines := (result.stderr or result.stdout).strip().splitlines()):
        console.print(f"    [dim]{lines[-1]}[/dim]")
    return False


def _project_uv() -> str | None:
    """uv, якого вимагає mise.toml фреймворку, — звідки б не запустили grunt update.

    find_uv() дає mise-шим, а шим обирає версію за поточною текою: з кореня
    бенча він падає «No version is set for shim: uv». ``mise which``
    у теці mise.toml повертає сам бінарник потрібної версії."""
    mise_bin = get_mise_bin()
    runtime_dir = _runtime_dir()
    if mise_bin and runtime_dir:
        result = subprocess.run(
            [mise_bin, "which", "uv"],
            cwd=str(runtime_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and (path := result.stdout.strip()):
            return path
    return find_uv()


def _update_runtimes() -> None:
    """Оновити mise, рантайми з mise.toml (Node.js, uv), Python і rclone.

    \b
    mise self-update   сам mise (не вийде, якщо він з пакета ОС — тоді через пакетний менеджер)
    mise upgrade       найновіші версії в межах mise.toml (node = "26" → останній 26.x)
    uv python upgrade  найновіший патч Python; venv дивиться на теку мінорної версії
                       (cpython-3.15-…), тож підхоплює його без перестворення
    rclone selfupdate  лише rclone, який завантажив сам фреймворк
    """
    mise_bin = get_mise_bin()
    if not mise_bin:
        console.print("  [yellow]⚠[/yellow]  mise не знайдено, пропускаю оновлення рантаймів")
    else:
        _step(
            [mise_bin, "self-update", "--yes"],
            "mise",
            quiet=True,
            version=[mise_bin, "--version"],
        )
        runtime_dir = _runtime_dir()
        if runtime_dir is None:
            console.print("  [dim]mise.toml не знайдено[/dim]")
        else:
            status = "Оновлюю рантайми з mise.toml (Node.js, uv тощо)..."
            before = versions.mise_tools(mise_bin, runtime_dir)
            if run_mise(runtime_dir, "install", quiet=True, status=status) and run_mise(
                runtime_dir, "upgrade", quiet=True, status=status
            ):
                after = versions.mise_tools(mise_bin, runtime_dir)
                if before is None or after is None:  # версій не прочитали
                    console.print("  [green]✓[/green] Рантайми з mise.toml оновлені")
                elif lines := versions.changes(before, after):
                    console.print("  [green]✓[/green] Рантайми з mise.toml оновлені:")
                    versions.print_changes(lines)
                else:
                    now = ", ".join(f"{tool} {v}" for tool, v in sorted(after.items()))
                    console.print(
                        "  [green]✓[/green] Рантайми з mise.toml: без змін"
                        + (f" [dim]({now})[/dim]" if now else "")
                    )
            else:
                console.print("  [yellow]⚠[/yellow]  Оновлення рантаймів завершилось з помилкою")

    # uv міг щойно оновитися через mise — шукаємо його після.
    uv_bin = _project_uv()
    if uv_bin:
        # Версію Python бачить venv проєкту: він дивиться на теку мінорної версії.
        python = helpers.get_venv_python()
        _step(
            [uv_bin, "python", "upgrade"],
            "Python" if python else "Python оновлено",
            quiet=True,
            version=[python, "--version"] if python else None,
        )

    if os.access(_MANAGED_RCLONE, os.X_OK):
        _step(
            [str(_MANAGED_RCLONE), "selfupdate"],
            "rclone",
            quiet=True,
            version=[str(_MANAGED_RCLONE), "version"],
        )


_APT_LISTS = Path("/var/lib/apt/lists")
_REBOOT_REQUIRED = Path("/var/run/reboot-required")
_OS_LIST_MAX = 8


_APT_TIMEOUT = 300


def _apt_refresh() -> bool:
    """`apt-get update` під root або через sudo без пароля.

    Без sudo без пароля списки не оновлюються — перелік тоді за тими, що
    вже є (unattended-upgrades/apt-daily оновлюють їх щодня)."""
    cmd = ["apt-get", "update", "-qq"]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=_APT_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def _sudo_login() -> bool:
    """Спитати пароль sudo (лише в терміналі й не під спінером — інакше
    спінер затирає запрошення і здається, що все зависло)."""
    if os.geteuid() == 0 or not _interactive():
        return False
    result = subprocess.run(
        ["sudo", "-v", "-p", "  [sudo] пароль для apt-get update: "], check=False
    )
    return result.returncode == 0


def _apt_lists_age() -> str | None:
    """Скільки тому оновлювались списки пакетів (за найновішим *Release)."""
    stamps = [p.stat().st_mtime for p in _APT_LISTS.glob("*Release")]
    if not stamps:
        return None
    hours = int((time.time() - max(stamps)) // 3600)
    return f"{hours // 24} д" if hours >= 48 else f"{hours} год"


def _apt_upgradable() -> list[tuple[str, bool, str, str]]:
    """Пакети ОС, які можна оновити: (назва, чи з репозиторію безпекових оновлень,
    встановлена версія, нова версія).

    Рядок `apt list --upgradable`:
    ``openssl/trixie-security 3.5.1-1+deb13u1 amd64 [upgradable from: 3.5.1-1]``"""
    result = subprocess.run(
        ["apt", "list", "--upgradable"],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "LANG": "C", "LC_ALL": "C"},
    )
    packages = []
    for line in result.stdout.splitlines():
        if "[upgradable from:" not in line or "/" not in line:
            continue
        name, rest = line.split("/", 1)
        fields = rest.split()
        origins, candidate = fields[0], fields[1] if len(fields) > 1 else "?"
        current = rest.rsplit("[upgradable from:", 1)[1].strip(" ]")
        security = any(o.endswith("-security") for o in origins.split(","))
        packages.append((name, security, current, candidate))
    return packages


def _check_os_updates() -> None:
    """Перевірити оновлення пакетів ОС (Debian/Ubuntu) — лише показати, не ставити.

    Оновлення ОС зачіпає не лише Ґрунт (ядро, OpenSSL, PostgreSQL, Redis),
    тож `sudo apt upgrade` адміністратор запускає сам, коли зручно."""
    if not shutil.which("apt-get"):
        console.print("  [dim]apt не знайдено — оновлення ОС не перевіряю[/dim]")
        return
    with console.status("  Оновлюю списки пакетів ОС (apt-get update)..."):
        refreshed = _apt_refresh()
    if not refreshed and _sudo_login():
        with console.status("  Оновлюю списки пакетів ОС (apt-get update)..."):
            refreshed = _apt_refresh()
    if refreshed:
        console.print("  [green]✓[/green] Списки пакетів ОС оновлено")
    else:
        age = _apt_lists_age()
        console.print(
            "  [yellow]⚠[/yellow]  apt-get update потребує sudo — перевіряю за наявними"
            f" списками{f' (оновлені {age} тому)' if age else ''}"
        )

    packages = _apt_upgradable()
    if not packages:
        console.print("  [green]✓[/green] Пакети ОС актуальні")
    else:
        # Безпекові першими; у кожного — з якої версії на яку.
        ordered = sorted(packages, key=lambda p: not p[1])
        security = [p for p in ordered if p[1]]
        mark = "[red]✗[/red]" if security else "[yellow]⚠[/yellow] "
        of_them = f", з них безпекових: {len(security)}" if security else ""
        console.print(
            f"  {mark} Можна оновити пакетів ОС: {len(packages)}{of_them} — sudo apt upgrade"
        )
        versions.print_changes(
            [
                f"{name} {current} → {candidate}" + (" (безпека)" if is_security else "")
                for name, is_security, current, candidate in ordered
            ],
            limit=_OS_LIST_MAX,
        )
    if _REBOOT_REQUIRED.exists():
        console.print("  [yellow]⚠[/yellow]  Після оновлення ОС потрібне перезавантаження сервера")


def _in_use() -> dict[str, list[str]]:
    """``{реальний шлях: [хто ним користується]}`` для інтерпретаторів, на які
    щось спирається: ``home`` кожного venv у домашній теці (фреймворк, додатки,
    uv tool, свої) і виконувані файли запущених процесів (сервер на старому
    Python ще працює, доки його не перезапустили)."""
    used: dict[str, list[str]] = {}
    home = Path.home()
    skip = {"node_modules", ".cache", ".git", ".npm", "site-packages", "dist"}
    for root, dirs, files in os.walk(home):
        depth = len(Path(root).relative_to(home).parts)
        # не заходимо в кеші/залежності; venv лежить не глибше ~/a/b/c/d/.venv
        dirs[:] = [d for d in dirs if d not in skip and depth < 6]
        if "pyvenv.cfg" not in files:
            continue
        try:
            for line in (Path(root) / "pyvenv.cfg").read_text().splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "home" and value.strip():
                    used.setdefault(os.path.realpath(value.strip()), []).append(
                        _venv_user(Path(root))
                    )
        except OSError:
            continue
    for exe in Path("/proc").glob("[0-9]*/exe"):
        try:
            path = os.path.realpath(exe)
        except OSError:
            continue
        used.setdefault(path, []).append(_process_user(exe.parent))
    return used


def _venv_user(venv: Path) -> str:
    """«venv ~/x → як перевести його на поточний Python»."""
    home = Path.home()
    shown = "~/" + str(venv.relative_to(home)) if venv.is_relative_to(home) else str(venv)
    py = f"{sys.version_info.major}.{sys.version_info.minor}"
    tools = Path(os.environ.get("UV_TOOL_DIR") or home / ".local/share/uv/tools")
    if venv.parent == tools:
        return f"uv tool {venv.name} → uv tool install --reinstall --python {py} {venv.name}"
    if (venv.parent / "pyproject.toml").is_file():
        project = (
            "~/" + str(venv.parent.relative_to(home)) if venv.is_relative_to(home) else venv.parent
        )
        return f"venv {shown} → cd {project} && uv sync --python {py}"
    # Окремий venv без проєкту: пакети не описані ніде, крім нього самого —
    # зберегти їх список, перестворити, поставити назад.
    reqs = f"/tmp/{venv.name.lstrip('.') or 'venv'}-requirements.txt"
    fix = (
        f"uv pip freeze --python {shown} > {reqs}"
        f" && uv venv --clear --python {py} {shown}"
        f" && uv pip install --python {shown} -r {reqs}"
    )
    return f"venv {shown} → {fix}"


def _process_user(proc: Path) -> str:
    """«процес 123 (grunt serve, 6 дн) → kill 123»."""
    try:
        argv = [
            a.decode(errors="replace") for a in (proc / "cmdline").read_bytes().split(b"\0") if a
        ]
    except OSError:
        argv = []
    # python /path/bin/grunt serve → grunt serve
    args = argv[1:] if argv and Path(argv[0]).name.startswith("python") and len(argv) > 1 else argv
    command = " ".join([Path(args[0]).name, *args[1:3]]) if args else "?"
    pid = proc.name
    try:
        state = (proc / "stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        state = ""
    if state == "T":
        # Зупинений (Ctrl+Z) не обробить SIGTERM, доки його не розбудити.
        fix = f"kill {pid} && kill -CONT {pid}"
        return f"процес {pid} ({command}, {_age(proc)}, зупинений Ctrl+Z) → {fix}"
    return f"процес {pid} ({command}, {_age(proc)}) → kill {pid}"


def _started_at(proc: Path) -> float | None:
    """Час старту процесу (epoch) або None, якщо його вже немає."""
    try:
        start = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
        # btime, не /proc/uptime: у контейнері (LXC) uptime — від старту
        # контейнера, а час старту процесу — від завантаження хоста.
        btime = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime ")
        )
        return btime + start / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _age(proc: Path) -> str:
    started = _started_at(proc)
    if started is None:
        return "?"
    seconds = time.time() - started
    if seconds >= 86400:
        return f"{int(seconds // 86400)} дн"
    if seconds >= 3600:
        return f"{int(seconds // 3600)} год"
    return f"{max(int(seconds // 60), 1)} хв"


_CACHE_TIMEOUT = 120


def _quick(cmd: list[str], env: dict[str, str] | None = None) -> None:
    """Чистка кешу — не варта того, щоб чекати на неї довше за пару хвилин."""
    try:
        subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=_CACHE_TIMEOUT,
            env={**os.environ, **(env or {})},
        )
    except subprocess.TimeoutExpired:
        console.print(
            f"  [yellow]⚠[/yellow]  {' '.join(cmd[-2:])}: довше {_CACHE_TIMEOUT} с, пропущено"
        )


def _uv_cache_holders() -> str:
    """Запущені ``uv run`` (тримають блокування кешу uv), напр. «процес 123 (uv run uvicorn)»."""
    found = []
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = cmdline.read_bytes().split(b"\0")
        except OSError:
            continue
        if len(argv) > 2 and argv[0].endswith(b"uv") and argv[1] == b"run":
            name = argv[2].decode(errors="replace")
            found.append(f"процес {cmdline.parent.name} (uv run {name})")
    return ", ".join(sorted(found))


def _print_cleanup_summary(removed: list[str], kept: list[str], notes: list[str]) -> None:
    """Зведення прибирання під підсумком оновлення: що звільнено, що ще
    тримають (хто і як його звільнити) — його прибере наступний `grunt update`."""
    if removed:
        console.print(f"  [dim]Видалено старі рантайми: {', '.join(removed)}[/dim]")
    if kept:
        console.print("  [yellow]Залишено старі рантайми (ще використовуються):[/yellow]")
        # Рядок на кожного користувача; спільну назву рантайму — один раз.
        shown = None
        for line in kept:
            label, _, user = line.partition(" — ")
            who, _, fix = user.partition(" → ")
            if label != shown:
                console.print(f"    {label}")
                shown = label
            console.print(f"      [dim]— {who}[/dim]")
            if fix:
                console.print(f"        [dim]звільнити:[/dim] [cyan]{fix}[/cyan]")
        console.print("  [dim]Наступний grunt update прибере їх, щойно вони звільняться.[/dim]")
    for note in notes:
        console.print(f"  [dim]{note}[/dim]")


def _current_pythons() -> set[Path]:
    """Теки Python, на яких працюють фреймворк (його .venv) і сам grunt-cli —
    вони поточні, а не «старі», навіть коли вільні."""
    found = {Path(os.path.realpath(sys.executable)).parent.parent}
    apps_dir = _find_apps_dir()
    cfg = apps_dir / "grunt" / ".venv" / "pyvenv.cfg" if apps_dir else None
    if cfg and cfg.is_file():
        for line in cfg.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home" and value.strip():
                found.add(Path(os.path.realpath(value.strip())).parent)
    return found


def _users_of(used: dict[str, list[str]], directory: Path) -> list[str]:
    """Усі, хто користується чимось у *directory* — один Python можуть
    тримати кілька venv і процесів одночасно."""
    prefix = f"{directory}/"
    return [w for path, who in used.items() if path.startswith(prefix) for w in who]


_MISE_PRUNABLE = re.compile(r"^mise (\S+?)@(\S+) is prunable", re.M)


def _cleanup_runtimes(prune_caches: bool = True) -> tuple[list[str], list[str], list[str]]:
    """Прибрати рантайми, які оновлення залишило без діла.

    Повертає ``(видалено, залишено, примітки)`` — рядки для зведення
    наприкінці; примітки — те, що пропущено, але це нормально (кеш uv, поки
    працює grunt serve).

    \b
    uv python   версії, на які не вказує жоден venv і не працює жоден процес
    mise        старі версії інструментів mise.toml (node, uv, python), так само
                лише вільні; rclone та інше, поставлене mise вручну, не чіпаємо
    uv cache prune, npm cache verify — невикористане з кешів (лише з *prune_caches*)
    """
    import json  # noqa: PLC0415
    import shutil  # noqa: PLC0415
    import tomllib  # noqa: PLC0415

    used = _in_use()
    removed: list[str] = []
    kept: list[str] = []
    notes: list[str] = []

    def remove(cmd: list[str], label: str) -> None:
        if _step(cmd, f"Видалено {label}", quiet=True):
            removed.append(label)
        else:
            kept.append(f"{label} — не вдалося видалити")

    uv_bin = _project_uv()
    if uv_bin:
        listed = subprocess.run(
            [uv_bin, "python", "list", "--only-installed", "--output-format", "json"],
            capture_output=True,
            text=True,
        )
        if listed.returncode:
            error = (listed.stderr or "").strip().splitlines() or [f"код {listed.returncode}"]
            notes.append(f"Python (uv) не чищено — uv python list: {error[-1]}")
        try:
            installs = json.loads(listed.stdout or "[]") if not listed.returncode else []
        except ValueError:
            installs = []
        managed = Path.home() / ".local" / "share" / "uv" / "python"
        current = _current_pythons()
        seen: set[str] = set()
        for py in installs:
            path = os.path.realpath(py.get("path") or "")
            if not path.startswith(f"{managed}/") or py["key"] in seen:
                continue  # системний Python; minor-посилання дублює версію
            seen.add(py["key"])
            install_dir = managed / path.removeprefix(f"{managed}/").split("/", 1)[0]
            label = f"Python {py.get('version') or py['key']} (uv)"
            if install_dir in current:
                continue
            if users := _users_of(used, install_dir):
                kept.extend(f"{label} — {who}" for who in users)
            else:
                remove([uv_bin, "python", "uninstall", py["key"]], label)
        if not prune_caches:
            pass  # кеші чистимо раз на _CACHE_PRUNE_EVERY
        elif holders := _uv_cache_holders():
            # prune бере ексклюзивне блокування кешу, а `uv run` (grunt serve)
            # тримає спільне весь час, поки працює — prune чекав би вічно.
            notes.append(f"Кеш uv не чищено — його тримає {holders}")
        else:
            _quick([uv_bin, "cache", "prune"], {"UV_LOCK_TIMEOUT": "30"})

    mise_bin = get_mise_bin()
    if mise_bin:
        tools: set[str] = set()
        runtime_dir = _runtime_dir()
        cli_dir = _get_cli_dir()
        for cfg in (runtime_dir and runtime_dir / "mise.toml", cli_dir and cli_dir / "mise.toml"):
            if cfg and cfg.is_file():
                with cfg.open("rb") as f:
                    tools.update(tomllib.load(f).get("tools", {}))
        if tools:
            plan = subprocess.run(
                [mise_bin, "prune", "--dry-run", *sorted(tools)],
                capture_output=True,
                text=True,
            )
            installs = Path.home() / ".local" / "share" / "mise" / "installs"
            for tool, version in _MISE_PRUNABLE.findall(plan.stdout + plan.stderr):
                label = f"{tool} {version} (mise)"
                if users := _users_of(used, installs / tool / version):
                    kept.extend(f"{label} — {who}" for who in users)
                else:
                    remove([mise_bin, "uninstall", f"{tool}@{version}"], label)

    npm = shutil.which("npm")
    if npm and prune_caches:
        _quick([npm, "cache", "verify"])
    return removed, kept, notes


def _update_python_packages() -> bool:
    """Оновити Python пакети (uv sync --locked за uv.lock, без нього --upgrade; або pip)."""
    import os  # noqa: PLC0415
    import shutil  # noqa: PLC0415

    # Перевіряємо наявність uv
    uv_bin = find_uv()
    if uv_bin:
        env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
        app_dir = _find_apps_dir()
        cwd_dir = str(app_dir / "grunt") if app_dir else None
        if cwd_dir:
            env["PWD"] = cwd_dir
        # uv.lock під git: ставимо рівно закомічені версії (нові приходять
        # комітом/релізом) і не переписуємо lock — інакше брудне дерево
        # зупинить наступне оновлення. Без lock (старий фреймворк) — --upgrade.
        locked = bool(cwd_dir) and (Path(cwd_dir) / "uv.lock").exists()
        mode = "--locked" if locked else "--upgrade"
        # --inexact: keep packages outside the framework's lock — the apps
        # (editable) and their dependencies, installed by `grunt app deps`.
        if run_captured(
            [uv_bin, "sync", mode, "--all-extras", "--inexact"],
            cwd=cwd_dir,
            env=env,
            status=f"Оновлюю Python пакети (uv sync {mode})...",
        ):
            console.print(f"  [yellow]⚠[/yellow]  uv sync {mode} завершився з помилкою")
            return False
        apps = run_captured(
            [uv_bin, "run", "python", "-m", FRAMEWORK_CLI_MODULE, "app", "deps"],
            cwd=cwd_dir,
            env=env,
            status="Встановлюю залежності додатків (grunt app deps)...",
        )
        if apps != 0:
            console.print(
                "  [yellow]⚠[/yellow]  Залежності додатків не встановились (grunt app deps)"
            )
            return False
        console.print("  [green]✓[/green] Python пакети оновлені (фреймворк + додатки)")
        return True

    # Fallback на pip
    pip_bin = shutil.which("pip") or shutil.which("pip3")
    if pip_bin:
        console.print("  [dim]uv не знайдено, оновлюю через pip...[/dim]")
        result = subprocess.run([pip_bin, "install", "--upgrade", "pip"], check=False)
        if result.returncode != 0:
            console.print("  [yellow]⚠[/yellow]  pip update завершився з помилкою")
            return False
        console.print("  [green]✓[/green] Python пакети оновлені")
        return True
    console.print("  [yellow]⚠[/yellow]  Ні uv, ні pip не знайдено")
    return False


def _report_versions(before: dict[str, str] | None, after: dict[str, str] | None) -> None:
    """Під рядками кроку — які пакети змінили версію (нове середовище — скільки встановлено).

    Знімок, якого не вдалося зняти (None), — нічого не показуємо, а не «все прибрано»."""
    if before is None or after is None:
        return
    if not before and after:
        console.print(f"    [dim]встановлено пакетів: {len(after)}[/dim]")
        return
    if lines := versions.changes(before, after):
        console.print(f"  Змінилось пакетів: {len(lines)}")
        versions.print_changes(lines)


def _install_pdf_browser() -> bool:
    """Chromium для друку в PDF (grunt/print/pdf.py фреймворку).

    Кожен реліз Playwright шукає свою збірку Chromium, тож після оновлення
    пакета стара збірка вже не підходить. Запускається завжди, не за
    відбитком: кеш ~/.cache/ms-playwright живе окремо від lock-файлів, а з
    уже встановленою збіркою команда нічого не завантажує. --only-shell —
    лише headless shell, яким друкує фреймворк (без повного Chrome, ~150 МБ).
    Застарілі збірки Playwright прибирає сам.
    """
    apps_dir = _find_apps_dir()
    python = apps_dir / "grunt" / ".venv" / "bin" / "python" if apps_dir else None
    if python is None or not python.exists():
        return True
    if run_captured(
        [str(python), "-m", "playwright", "install", "--only-shell", "chromium"],
        status="Перевіряю Chromium для PDF (playwright install)...",
    ):
        console.print(
            "  [yellow]⚠[/yellow]  Chromium для PDF не встановився — друк у PDF не працюватиме"
        )
        return False
    console.print("  [green]✓[/green] Chromium для PDF встановлений")
    return True


def _interactive() -> bool:
    return sys.stdin.isatty()


def _run_npm_install(app_dir: Path) -> bool:
    """Встановити npm пакети за package-lock.json."""
    import shutil  # noqa: PLC0415

    mise = shutil.which("mise")
    if mise:
        npm_run = [mise, "exec", "--", "npm"]
    else:
        npm = shutil.which("npm")
        if not npm:
            console.print("  [yellow]⚠[/yellow]  npm не знайдено")
            return False
        npm_run = [npm]

    status = f"Встановлюю npm пакети ({app_dir.name})..."
    # Без звіту audit/fund: виправити його тут не можна (див. нижче) — це щотижневий
    # PR оновлення залежностей у репозиторії (.github/workflows/deps.yml).
    install = [*npm_run, "install", "--no-audit", "--no-fund"]
    no_lock = [*install, "--no-package-lock"]

    if _package_lock_stale(app_dir):
        # Із застарілим lock звичайний install гарантовано впаде з ERESOLVE —
        # одразу розв'язуємо за package.json.
        _warn_stale_lock(app_dir.name)
    else:
        result = run_captured(install, cwd=app_dir, status=status)
        # Без `npm audit fix`: він переписує закомічений package-lock.json фреймворку,
        # і наступний git pull конфліктує. Версії пакетів приходять лише з lock-файла.
        if result == 0:
            console.print("  [green]✓[/green] npm пакети встановлені")
            return True
        console.print("  [dim]Повторна спроба без package-lock.json...[/dim]")

    if run_captured(no_lock, cwd=app_dir, status=status) == 0:
        console.print("  [green]✓[/green] npm пакети встановлені (без package-lock.json)")
        return True

    # Чиста установка, але старий node_modules відкладаємо, а не видаляємо:
    # якщо й вона впаде, повертаємо його, щоб було з чим зібрати фронтенд.
    nm = app_dir / "node_modules"
    backup = app_dir / "node_modules.bak"
    if nm.exists():
        console.print("  [dim]Чиста установка node_modules, повторна спроба...[/dim]")
        shutil.rmtree(backup, ignore_errors=True)
        nm.rename(backup)
        if run_captured(no_lock, cwd=app_dir, status=status) == 0:
            shutil.rmtree(backup, ignore_errors=True)
            console.print("  [green]✓[/green] npm пакети встановлені (чиста установка)")
            return True
        shutil.rmtree(nm, ignore_errors=True)
        backup.rename(nm)
        console.print("  [dim]Повернуто попередній node_modules[/dim]")

    console.print("  [yellow]⚠[/yellow]  npm install завершився з помилкою")
    return False


_BACKUP_FILE = re.compile(r"^(\d{8}-\d{6})-database\.")
# Бази ще немає (сайт створено з --no-migrate): копіювати нічого.
# Скільки секунд чекати на чужу резервну копію (повна, з файлами, буває довгою)
_BACKUP_WAIT = 3600
# click < 8.2: «No such option: --wait»; новіший: «No such option '--wait'».
_NO_WAIT_OPTION = re.compile(r"No such option:? '?--wait")
_NO_DATABASE = re.compile(r"No such file or directory: \S*grunt\.db|database \S+ does not exist")


# Рядок стадії `grunt db backup` без терміналу («Стиснення бази даних (1/2)»):
# не рядок логу (з часу) і не результат («database  /шлях»).
_BACKUP_STAGE = re.compile(r"^(?!\d{4}-\d\d-\d\dT)(?!\w+ +/)(?!(Error|Usage|Try) )\S")
# Стадії `grunt migrate`: «── Site: x ──», «[3/4] DocType tables…».
_MIGRATE_STAGE = re.compile(r"^(── Site|\[\d+/\d+\])")
# Застосунок, чию версію міграція записала в базу: «hrm: 0.5.0 → 0.6.0».
_APP_VERSION = re.compile(r"^[\w.-]+: \S+ → \S+$")


def _backup_id(output: str) -> str | None:
    """Id копії з рядка ``database  <шлях>`` виводу ``grunt db backup``.

    Беремо ім'я файлу, а не перший збіг у тексті: каталог сайту теж може
    виглядати як id.
    """
    for line in output.splitlines():
        kind, _, path = line.strip().partition(" ")
        if kind == "database" and path.strip():
            found = _BACKUP_FILE.match(Path(path.strip()).name)
            if found:
                return found.group(1)
    return None


def _backup_before_migrate(site: str | None, wanted: bool | None) -> str | bool | None:
    """Резервна копія бази сайту *site* перед міграціями (``grunt db backup --no-files``).

    *wanted*: True / False з ``--backup`` / ``--no-backup``; None — спитати в
    терміналі (типово «так»), без терміналу (скрипт, cron) — так.

    Повертає id копії; None — копію не просили або бази ще немає; False —
    копія не вдалась (тоді міграцію не запускаємо: відкотитися не було б до чого).
    """
    if wanted is None:
        wanted = not sys.stdin.isatty() or click.confirm(
            "  Зробити резервну копію бази перед міграціями?", default=True
        )
    if not wanted:
        console.print("  [dim]Без резервної копії (--no-backup)[/dim]")
        return None
    grunt_bin = helpers.get_venv_grunt()
    bench = get_bench_dir()
    if not grunt_bin or bench is None:
        console.print("  [red]✗[/red] Резервна копія: backend venv не знайдено")
        return False
    env = {**os.environ}
    dotenv = helpers.get_dotenv_path()
    if dotenv:
        env["DOTENV_PATH"] = dotenv
    cmd = [*grunt_bin, "db", "backup", "--no-files"]
    if site:
        cmd += ["--site", site]

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        # Щогодинна копія worker-а може саме йти: чекаємо на неї, а не здаємось.
        # Стадії копії (ядро пише їх у stderr) видно в спінері.
        return run_streamed(
            cmd,
            cwd=bench / "apps" / "grunt",
            env=env,
            status="Резервна копія бази (чекаю, якщо вже йде інша):",
            live=_BACKUP_STAGE,
        )

    try:
        result = run([*cmd, "--wait", str(_BACKUP_WAIT)])
        if result.returncode != 0 and _NO_WAIT_OPTION.search(result.stdout or ""):
            result = run(cmd)  # ядро старіше за --wait
    except OSError as e:
        console.print(f"  [red]✗[/red] Резервну копію не зроблено ({e}) — міграцію не запущено")
        return False
    output = result.stdout or ""
    backup_id = _backup_id(output) if result.returncode == 0 else None
    if backup_id:
        console.print(f"  [green]✓[/green] Резервна копія бази: {backup_id}")
        return backup_id
    if result.returncode != 0 and _NO_DATABASE.search(output):
        console.print("  [dim]Бази ще немає — копіювати нічого[/dim]")
        return None
    console.print("  [red]✗[/red] Резервну копію не зроблено — міграцію не запущено")
    tail = "\n".join(output.strip().splitlines()[-5:])
    if tail:
        console.print(f"    [dim]{tail}[/dim]")
    return False


def _run_migrations(site: str | None) -> bool:
    """Повна ``grunt migrate`` фреймворку: Alembic + DocType-таблиці + fixtures.

    Окремим процесом із venv проєкту — там уже новий код після git pull.
    """
    if site is None and get_current_site() is None:
        console.print("  [yellow]⚠[/yellow]  grunt.site не знайдено")
        return False
    code = venv_delegate(
        "migrate",
        site=site,
        quiet=True,
        status="Застосовую міграції:",
        live=_MIGRATE_STAGE,
        keep=_APP_VERSION,
    )
    if code == -1:
        console.print("  [yellow]⚠[/yellow]  Backend venv не знайдено (apps/grunt/.venv)")
        return False
    if code != 0:
        console.print("  [yellow]⚠[/yellow]  Міграції завершилися з помилкою")
        return False
    console.print("  [green]✓[/green] Міграції завершені")
    return True


_MAINTENANCE_MESSAGE = "Оновлення системи"


def _maintenance(action: str, site: str | None) -> bool | None:
    """``grunt maintenance on|off --source update`` фреймворку для *site*.

    ``None`` — фреймворк ще не знає цієї команди (старий реліз: click повертає
    2) або venv немає; ``False`` — команда впала.
    """
    message = [_MAINTENANCE_MESSAGE] if action == "on" else []
    code = venv_delegate(
        "maintenance", action, *message, "--source", "update", site=site, quiet=True
    )
    if code in (2, -1):
        console.print("  [dim]Режим обслуговування недоступний у цій версії фреймворку[/dim]")
        return None
    if code != 0:
        console.print(f"  [yellow]⚠[/yellow]  grunt maintenance {action} завершилась з помилкою")
        return False
    if action == "on":
        console.print("  [green]✓[/green] Режим обслуговування увімкнено (лише перегляд)")
    else:
        console.print("  [green]✓[/green] Режим обслуговування вимкнено")
    return True


def _print_maintenance_left(site_name: str | None) -> None:
    on_site = f" --site {site_name}" if site_name else ""
    console.print(
        "[bold red]Режим обслуговування лишився увімкненим — перевірте сайт і виконайте: "
        f"grunt maintenance off{on_site}[/bold red]"
    )


def _update_mode_left(site_dir: Path | None) -> bool:
    """Чи лишився режим обслуговування, увімкнений оновленням (``source: update``)."""
    flag = site_dir / "maintenance.json" if site_dir else None
    if flag is None or not flag.is_file():
        return False
    try:
        return json.loads(flag.read_text()).get("source") == "update"
    except (OSError, ValueError, AttributeError):
        return False


def _restart_production(migrated: bool) -> bool:
    """На проді (є systemd-сервіси проєкту): зібрати фронтенд і перезапустити.

    У розробці код підхоплює ``--reload`` ``grunt serve``, а на нові рантайми
    й пакети його перезапускає _restart_dev_serve. Повертає False, якщо
    перезапуск прода не вдався.
    """
    bench = get_bench_dir()
    units = installed_units(bench) if bench else []
    if bench is None or not units:
        if bench is not None:
            _restart_dev_serve(bench)
        return True
    if not migrated:
        console.print(
            "  [yellow]⚠[/yellow]  Міграція не вдалася — сервіси НЕ перезапущено. "
            "Виправте й виконайте [cyan]grunt migrate && grunt restart[/cyan]"
        )
        return False

    if not run_mise(
        bench / "apps" / "grunt", "build", quiet=True, status="Збираю фронтенд (mise run build)..."
    ):
        console.print("  [yellow]⚠[/yellow]  Збірка фронтенду не вдалася — сервіси НЕ перезапущено")
        return False
    console.print("  [green]✓[/green] Фронтенд зібрано")
    return restart_units(units)


# Процеси, які `grunt serve` запускає: їх старт — після `uv run`/npm, тож
# пакети, змінені пізніше, вони ще не бачили.
_SERVE_CHILD_MARKERS = ("grunt.main:app", "grunt.tasks.worker:broker", "vite")


def _process_tree(root: int) -> list[int]:
    """Усі нащадки процесу *root* (без нього самого)."""
    children: dict[int, list[int]] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            ppid = int(stat.read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(stat.parent.name))
    found: list[int] = []
    queue = [root]
    while queue:
        for child in children.get(queue.pop(), []):
            found.append(child)
            queue.append(child)
    return found


def _cmdline(pid: int) -> str:
    try:
        return (
            Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        )
    except OSError:
        return ""


def _serve_stale(pid: int, bench: Path) -> str | None:
    """Чому `grunt serve` *pid* треба перезапустити, або None — він актуальний.

    \b
    старий рантайм  він сам чи його процес працює на Python/Node.js, які
                    оновлення вже замінило (тримає їх від прибирання)
    нові пакети     venv фреймворку чи node_modules змінились після старту
                    його серверів (--reload підхоплює код, але не їх)
    """
    tree = _process_tree(pid)
    current = _current_pythons()
    uv_pythons = Path.home() / ".local" / "share" / "uv" / "python"
    node_installs = Path.home() / ".local" / "share" / "mise" / "installs" / "node"
    node = _current_node()
    for proc in (pid, *tree):
        try:
            exe = Path(os.path.realpath(f"/proc/{proc}/exe"))
        except OSError:
            continue
        if exe.is_relative_to(uv_pythons) and not any(exe.is_relative_to(c) for c in current):
            return "старий Python"
        if node is not None and exe.is_relative_to(node_installs) and not exe.is_relative_to(node):
            return "старий Node.js"

    servers = [p for p in tree if any(m in _cmdline(p) for m in _SERVE_CHILD_MARKERS)]
    starts = [t for p in servers or tree if (t := _started_at(Path(f"/proc/{p}"))) is not None]
    if not starts:
        return None
    started = min(starts)
    grunt_dir = bench / "apps" / "grunt"
    marks = [
        grunt_dir / ".venv" / "pyvenv.cfg",
        *(grunt_dir / ".venv" / "lib").glob("python*/site-packages"),
        grunt_dir / "node_modules" / ".package-lock.json",
    ]
    for mark in marks:
        try:
            if mark.stat().st_mtime > started:
                return "нові пакети"
        except OSError:
            continue
    return None


def _current_node() -> Path | None:
    """Тека поточного Node.js з mise.toml проєкту (None — невідомо)."""
    mise_bin = get_mise_bin()
    runtime_dir = _runtime_dir()
    if not (mise_bin and runtime_dir):
        return None
    which = subprocess.run(
        [mise_bin, "which", "node"], cwd=str(runtime_dir), capture_output=True, text=True
    )
    if which.returncode or not which.stdout.strip():
        return None
    # …/installs/node/26.1.0/bin/node → …/installs/node/26.1.0
    return Path(os.path.realpath(which.stdout.strip())).parent.parent


def _restart_dev_serve(bench: Path, timeout: float = 60) -> None:
    """Перезапустити `grunt serve` цього bench-у, якщо він на старому.

    Він сам перезапускається в своєму терміналі за RESTART_SIGNAL (stop +
    exec) — тут лише попросити й дочекатися, поки старі процеси підуть, а
    нові сервери підніматимуться. Після цього прибирання звільнить старі
    рантайми в тому ж запуску.
    """
    from grunt_cli.commands import serve as serve_cmd  # noqa: PLC0415

    if not Path("/proc").is_dir():
        return
    pids = serve_cmd._find_old_supervisors(bench)
    if not pids:
        console.print("  [dim]Розробка: grunt serve не запущено — перезапускати нічого[/dim]")
        return
    for pid in pids:
        reason = _serve_stale(pid, bench)
        if reason is None:
            console.print(
                f"  [green]✓[/green] grunt serve (PID {pid}) актуальний — код підхопить --reload"
            )
            continue
        if not serve_cmd._running(pid):
            continue
        if _proc_state(pid) == "T":
            console.print(
                f"  [yellow]⚠[/yellow]  grunt serve (PID {pid}, {reason}) зупинений Ctrl+Z —"
                " продовжте його (fg) і перезапустіть"
            )
            continue
        if not serve_cmd.catches_restart(pid):
            # Стара версія CLI: SIGUSR1 її вбив би, а не перезапустив.
            console.print(
                f"  [yellow]⚠[/yellow]  grunt serve (PID {pid}, {reason}) ще не вміє"
                " перезапускатися сам — перезапустіть його вручну (Ctrl+C, grunt serve)"
            )
            continue
        old = set(_process_tree(pid))
        had_backend = any("grunt.main:app" in _cmdline(p) for p in old)
        with console.status(f"Перезапускаю grunt serve (PID {pid}, {reason})..."):
            os.kill(pid, serve_cmd.RESTART_SIGNAL)
            deadline = time.monotonic() + timeout
            up = False
            while time.monotonic() < deadline and serve_cmd._running(pid):
                tree = set(_process_tree(pid))
                gone = not any(serve_cmd._running(p) for p in old)
                up = not had_backend or any("grunt.main:app" in _cmdline(p) for p in tree - old)
                if gone and up:
                    break
                time.sleep(0.3)
        if not serve_cmd._running(pid):
            console.print(
                f"  [red]✗[/red] grunt serve (PID {pid}) не піднявся після перезапуску —"
                " запустіть його вручну"
            )
        elif any(serve_cmd._running(p) for p in old) or not up:
            console.print(
                f"  [yellow]⚠[/yellow]  grunt serve (PID {pid}) перезапускається довше"
                f" {int(timeout)} с — подивіться його термінал"
            )
        else:
            console.print(f"  [green]✓[/green] grunt serve перезапущено (PID {pid}, {reason})")


def _proc_state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def _find_bench_dir() -> Path | None:
    """Шукає кореневу директорію bench-проєкту."""
    return get_bench_dir()


def _find_apps_dir() -> Path | None:
    """Повертає директорію apps/."""
    bench = get_bench_dir()
    if bench:
        return bench / "apps"
    site = get_site_dir()
    if site and (site / "apps").is_dir():
        return site / "apps"
    return None


def _target_site_dir(site: str | None) -> Path | None:
    """Директорія сайту, який оновлюємо: --site або поточний."""
    if site and (bench := get_bench_dir()) is not None:
        return bench / "sites" / site
    current = get_current_site()
    # Без sites/ сайт у проєкті один — іншу назву поточним сайтом не підміняємо.
    if site and current is not None and current.name != site:
        return None
    return current


def _require_project(site: str | None, *, need_site: bool) -> None:
    """Зупинити оновлення до першої зміни, якщо немає проєкту чи сайту для міграції."""
    apps_dir = _find_apps_dir()
    if apps_dir is None or not (apps_dir / "grunt").is_dir():
        console.print(
            f"[red]✗[/red] Проєкт Grunt не знайдено: {escape(str(Path.cwd()))}", soft_wrap=True
        )
        console.print("  Перейдіть у папку проєкту (де є apps/ і sites/) і повторіть.")
        console.print("  Оновити лише сам CLI: [cyan]grunt update cli[/cyan]")
        raise SystemExit(1)
    if not need_site:
        return
    site_dir = _target_site_dir(site)
    if site_dir is None or not (site_dir / "grunt.site").is_file():
        name = f": {escape(site)}" if site else ""
        console.print(f"[red]✗[/red] Сайт не знайдено{name}", soft_wrap=True)
        console.print("  Вкажіть наявний сайт: [cyan]grunt update --site <домен>[/cyan]")
        console.print("  Оновити без міграцій БД: [cyan]grunt update --skip-migrate[/cyan]")
        raise SystemExit(1)


def _get_cli_dir() -> Path | None:
    """Повертає директорію grunt-cli (editable install)."""
    # Editable-встановлення (uv tool install --editable, як робить bootstrap):
    # код, що зараз виконується, і є робочою копією репозиторію.
    import grunt_cli  # noqa: PLC0415

    source = Path(grunt_cli.__file__).resolve().parent.parent
    if (source / ".git").exists():
        return source

    default_dir = Path.home() / ".grunt-cli"
    if (default_dir / ".git").exists():
        return default_dir
    return None


# ── Пропуск кроків, де нічого не змінилось ──────────────────────────
# Після успішного кроку запамʼятовуємо відбиток того, від чого він залежить;
# наступний запуск із тим самим відбитком крок пропускає. Невдалий крок
# відбиток не оновлює — його повторить наступний grunt update. Видалити
# файл (або --full) — пройти всі кроки.
_STATE_FILE = (
    Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "grunt/update-state.json"
)
_CACHE_PRUNE_EVERY = 7 * 86400

# Від цих файлів залежить, що встановлено: пакети, рантайми, depends_on.
_DEP_FILES = (
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "package-lock.json",
    "mise.toml",
)


class _State:
    """Відбитки, на яких кроки grunt update востаннє пройшли успішно."""

    def __init__(self, full: bool):
        self.full = full
        self.skipped = False
        try:
            self.data = json.loads(_STATE_FILE.read_text())
        except (OSError, ValueError):
            self.data = {}

    def fresh(self, key: str, fingerprint: str | None) -> bool:
        """Крок *key* уже пройдено на цьому відбитку — його можна пропустити."""
        if self.full or fingerprint is None or self.data.get(key) != fingerprint:
            return False
        self.skipped = True
        return True

    def due(self, key: str, every: float) -> bool:
        """Періодичний крок: востаннє був довше ніж *every* секунд тому."""
        return self.full or time.time() - float(self.data.get(key) or 0) >= every

    def mark(self, key: str, value: str | float | None) -> None:
        if value is None:
            return
        self.data[key] = value
        try:
            _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            tmp.replace(_STATE_FILE)
        except OSError:
            pass  # без стану наступний запуск просто пройде всі кроки


def _dep_content(path: Path) -> bytes:
    """Те з *path*, від чого залежить встановлене.

    Назва, опис, коментарі pyproject.toml / package.json і задачі mise.toml,
    крім deps / install, пакетів не міняють — їхня правка не перевстановлює
    їх. Lock-файли — повністю: вони й є версіями пакетів."""
    import tomllib  # noqa: PLC0415

    data = path.read_bytes()
    try:
        if path.name == "pyproject.toml":
            doc = tomllib.loads(data.decode())
            project, tool = doc.get("project", {}), doc.get("tool", {})
            keep = {
                **{
                    k: project.get(k)
                    for k in (
                        "requires-python",
                        "dependencies",
                        "optional-dependencies",
                        "scripts",
                        "gui-scripts",
                        "entry-points",
                    )
                },
                "dependency-groups": doc.get("dependency-groups"),
                "build-system": doc.get("build-system"),
                "uv": tool.get("uv"),
                "hatch": tool.get("hatch"),
                # додатки, які `grunt app deps` ставить разом із цим
                "depends_on": tool.get("grunt", {}).get("depends_on"),
            }
        elif path.name == "package.json":
            doc = json.loads(data)
            keep = {k: doc.get(k) for k in (*_NPM_DEP_KEYS, "overrides", "workspaces")}
        elif path.name == "mise.toml":
            doc = tomllib.loads(data.decode())
            tasks = doc.get("tasks", {})
            keep = {
                "tools": doc.get("tools"),
                "deps": tasks.get("deps"),
                "install": tasks.get("install"),
            }
        else:
            return data
    except (ValueError, UnicodeDecodeError):
        return data  # не розібрався — хай рахується весь
    return json.dumps(keep, sort_keys=True, default=str).encode()


def _deps_fingerprint(*dirs: Path) -> str:
    """Відбиток залежностей: те з _DEP_FILES, що визначає пакети (_dep_content),
    і наявність .venv/node_modules (видалили node_modules — встановити заново)."""
    h = hashlib.sha256()
    for d in dirs:
        h.update(f"{d}\0{(d / '.venv').is_dir()}{(d / 'node_modules').is_dir()}\0".encode())
        for name in _DEP_FILES:
            try:
                h.update(name.encode() + b"\0" + _dep_content(d / name) + b"\0")
            except OSError:
                h.update(name.encode() + b"\0-\0")
    return h.hexdigest()


def _project_dirs() -> list[Path]:
    """Фреймворк і всі додатки з apps/."""
    apps_dir = _find_apps_dir()
    if apps_dir is None or not apps_dir.is_dir():
        return []
    return sorted(p for p in apps_dir.iterdir() if p.is_dir() and not p.name.startswith("."))


def _code_fingerprint(dirs: list[Path]) -> str | None:
    """Відбиток коду: HEAD, незакомічені правки й нові файли кожного репозиторію.

    None — якщо є тека не під git: її зміни не відстежити, крок не пропускаємо.
    """
    if not dirs:
        return None
    h = hashlib.sha256()
    for d in dirs:
        if not (d / ".git").exists():
            return None
        head = _git(d, "rev-parse", "HEAD").stdout
        diff = _git(d, "diff", "HEAD").stdout
        h.update(f"{d}\0{head}\0{diff}\0".encode())
        # Нові файли (свіжий DocType у розробці) — за назвою, розміром і часом зміни.
        untracked = _git(d, "ls-files", "--others", "--exclude-standard", "-z").stdout
        for name in untracked.split("\0"):
            try:
                st = (d / name).stat() if name else None
            except OSError:
                st = None
            if st:
                h.update(f"{name}\0{st.st_size}\0{st.st_mtime_ns}\0".encode())
    return h.hexdigest()


def _runtime_fingerprint() -> str:
    """Python фреймворку й Node.js — після їх оновлення сервіси треба перезапустити."""
    h = hashlib.sha256()
    apps_dir = _find_apps_dir()
    exes = [apps_dir / "grunt" / ".venv" / "bin" / "python"] if apps_dir else []
    mise_bin = get_mise_bin()
    runtime_dir = _runtime_dir()
    if mise_bin and runtime_dir:
        node = subprocess.run(
            [mise_bin, "which", "node"], cwd=str(runtime_dir), capture_output=True, text=True
        )
        if node.returncode == 0 and node.stdout.strip():
            exes.append(Path(node.stdout.strip()))
    for exe in exes:
        try:
            real = Path(os.path.realpath(exe))
            h.update(f"{real}\0{real.stat().st_mtime_ns}\0".encode())
        except OSError:
            h.update(f"{exe}\0-\0".encode())
    return h.hexdigest()


_COMPONENTS = ("cli", "framework", "apps", "deps")


@click.command()
@click.argument("component", required=False, type=click.Choice(_COMPONENTS))
@click.option("--cli", "update_cli", is_flag=True, default=False, help="Оновити тільки CLI")
@click.option(
    "--framework", "update_framework", is_flag=True, default=False, help="Оновити тільки фреймворк"
)
@click.option("--apps", "update_apps", is_flag=True, default=False, help="Оновити тільки додатки")
@click.option(
    "--deps",
    "update_deps",
    is_flag=True,
    default=False,
    help="Оновити системні залежності (Python, Node.js тощо)",
)
@click.option("--skip-os", is_flag=True, default=False, help="Не перевіряти оновлення ОС (apt)")
@click.option("--skip-packages", is_flag=True, default=False, help="Не оновлювати Python пакети")
@click.option("--skip-npm", is_flag=True, default=False, help="Не встановлювати npm пакети")
@click.option("--skip-migrate", is_flag=True, default=False, help="Не запускати міграції БД")
@click.option(
    "--backup/--no-backup",
    default=None,
    help="Резервна копія бази перед міграціями (типово — спитати; без терміналу — так)",
)
@click.option(
    "--no-deps", is_flag=True, default=False, help="Не встановлювати залежності після оновлення"
)
@click.option(
    "--keep-old",
    is_flag=True,
    default=False,
    help="Не видаляти старі версії Python/Node.js/uv і не чистити кеші",
)
@click.option(
    "--no-restart",
    is_flag=True,
    default=False,
    help="Не перезапускати сервіси (прод: і не збирати фронтенд) чи grunt serve (розробка)",
)
@click.option(
    "--tag",
    is_flag=False,
    flag_value="latest",
    default=None,
    metavar="[vX.Y.Z]",
    help="Фреймворк на реліз-тег (без значення — найновіший; з версією — закріпити/відкотити)."
    " Додатки — на свій найновіший реліз",
)
@click.option(
    "--branch",
    "follow_branch",
    is_flag=True,
    default=False,
    help="Голова гілки замість релізів (і повернення з тегу на гілку)",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Відкотити реліз, навіть якщо в базі вже є його міграції (після відновлення бекапу)",
)
@click.option(
    "--full",
    is_flag=True,
    default=False,
    help="Пройти всі кроки, навіть ті, де з минулого запуску нічого не змінилось",
)
@click.option("--site", default=None, help="Назва сайту (для migrate)")
@click.option(
    "-v", "--verbose", is_flag=True, help="Повний вивід uv/mise/npm/міграцій замість стислого"
)
def update(
    component: str | None,
    update_cli: bool,
    update_framework: bool,
    update_apps: bool,
    update_deps: bool,
    skip_os: bool,
    skip_packages: bool,
    skip_npm: bool,
    skip_migrate: bool,
    backup: bool | None,
    no_deps: bool,
    keep_old: bool,
    no_restart: bool,
    tag: str | None,
    follow_branch: bool,
    force: bool,
    full: bool,
    site: str | None,
    verbose: bool,
) -> None:
    """Оновити CLI, фреймворк, додатки, пакети та схему БД.

    \b
    Запускати в папці проєкту: без проєкту чи сайту оновлення не почнеться
    (поза проєктом працює лише grunt update cli).

    \b
    Послідовність:
      1. git fetch + rebase для CLI
      2. ОС (Debian/Ubuntu): apt-get update і перелік пакетів, які можна
         оновити (безпекові — першими), та чи треба перезавантаження. Лише
         перевірка: sudo apt upgrade — вручну (--skip-os — не перевіряти)
      3. mise self-update, mise install + upgrade (Node.js, uv у межах mise.toml),
         uv python upgrade (патч Python), rclone selfupdate — до залежностей
         фреймворку, щоб venv створював уже новий uv
      4. git fetch + rebase для фреймворку та додатків (+ mise run deps)
      5. uv sync --locked --inexact + grunt app deps (клонує відсутні додатки з
         depends_on, ставить Python пакети фреймворку й додатків) +
         playwright install --only-shell chromium (Chromium для PDF)
      6. npm install
      7. резервна копія бази (grunt db backup --no-files; спитає, без терміналу —
         зробить; --no-backup — без неї), далі grunt migrate (Alembic +
         DocType-таблиці + fixtures). Копія не вдалась — міграції немає. Id
         копії й команда відкату — у підсумку. На час бекапу, міграцій і
         перезапуску сайт — у режимі обслуговування (лише перегляд, grunt
         maintenance); збій чи перерване оновлення лишають режим увімкненим
      8. прод (є systemd-сервіси): mise run build + перезапуск сервісів
      9. прибирання: невикористані версії Python (uv) і mise-інструментів,
         кеші uv/npm раз на тиждень (--keep-old — не чистити)

    \b
    Кроки, де з минулого успішного запуску нічого не змінилось, пропускаються:
    встановлення пакетів (ті самі lock-файли, pyproject.toml, mise.toml),
    міграції (той самий код фреймворку й додатків), збірка й
    перезапуск на проді (той самий код і рантайми). git fetch усіх
    репозиторіїв іде паралельно. --full — пройти всі кроки (напр. після
    grunt db restore, якщо базу треба домігрувати).

    \b
    Версії: на проді (є systemd-сервіси) фреймворк і додатки ставляться на
    найновіший реліз-тег vX.Y.Z; репозиторій без тегів, як і в розробці,
    оновлюється до голови гілки. Репозиторій, уже поставлений на тег,
    оновлюється до новішого тегу.

    \b
    Без прапорців оновлює все.
    З прапорцями — тільки вказані компоненти.

    \b
    Приклади:
      grunt update                  оновити все
      grunt update cli              оновити тільки сам grunt-cli
      grunt update framework        тільки фреймворк (+ пакети, npm, міграції)
      grunt update --deps           оновити тільки системні залежності (+ перевірка ОС)
      grunt update --skip-os        без перевірки оновлень ОС
      grunt update --apps           тільки додатки + пакети + міграції
      grunt update --skip-migrate   без міграцій БД
      grunt update --no-backup      без резервної копії бази перед міграціями
      grunt update --no-restart     без перезапуску сервісів чи grunt serve
      grunt update --no-deps        без перевстановлення залежностей
      grunt update --tag            фреймворк і додатки — на найновіші релізи
      grunt update framework --tag v0.2.0   закріпити (або відкотити) версію
      grunt update --branch         голова гілки замість релізів
      grunt update -v               повний вивід підпроцесів (для діагностики)
      grunt update --full           не пропускати кроки без змін

    \b
    Пакети ставляться рівно за закоміченими lock-файлами — update версій не
    змінює. Новіші версії приносить щотижневий PR оновлення залежностей у
    репозиторії (.github/workflows/deps.yml): у розробці — після його злиття,
    на проді — з релізом.
    """
    helpers.VERBOSE = verbose
    if tag is not None and follow_branch:
        raise click.UsageError("--tag і --branch взаємовиключні")
    bench = get_bench_dir()
    production = bool(bench and installed_units(bench))
    app_tag = None if tag is None else "latest"
    # Відкат із --force іде після відновлення бекапу — базу треба мігрувати.
    state = _State(full=full or force)

    # `grunt update cli` == `grunt update --cli` тощо
    update_cli = update_cli or component == "cli"
    update_framework = update_framework or component == "framework"
    update_apps = update_apps or component == "apps"
    update_deps = update_deps or component == "deps"

    # Якщо жоден прапорець не вказано — оновлюємо все
    update_all = not (update_cli or update_framework or update_apps or update_deps)
    # Лише CLI — пакети, npm і міграції проєкту не чіпаємо (можна й поза проєктом).
    cli_only = update_cli and not (update_framework or update_apps or update_deps)

    console.print("[bold]⚡ Grunt Update[/bold]")
    console.print()
    if not cli_only:
        _require_project(site, need_site=not skip_migrate)

    # ── 0. git fetch усіх репозиторіїв разом ────────────────────────
    _prefetched.clear()
    to_fetch: list[tuple[Path, str | None]] = []
    if (update_all or update_cli) and (cli_dir := _get_cli_dir()):
        to_fetch.append((cli_dir, None))
    for d in _project_dirs():
        if d.name == "grunt" and (update_all or update_framework):
            to_fetch.append((d, tag))
        elif d.name != "grunt" and (update_all or update_apps):
            to_fetch.append((d, app_tag))
    fetch_plan = []
    for d, t in to_fetch:
        if (d / ".git").exists():
            release = _wants_release(d, tag=t, branch=follow_branch, production=production)
            fetch_plan.append((d, _TAG_FETCH if release else ()))
    _prefetch(fetch_plan)

    # Версії пакетів «до»: кроки 5 і 6 покажуть, з якої версії на яку змінились.
    start_apps = _find_apps_dir()
    npm_dir = start_apps / "grunt" if start_apps else None
    py_before = None if skip_packages else versions.python_packages(helpers.get_venv_python())
    npm_before = None if skip_npm else versions.npm_packages(npm_dir)

    updated_something = False

    # ── 1. CLI ──────────────────────────────────────────────────────
    if update_all or update_cli:
        console.print("[bold cyan]CLI[/bold cyan]")
        cli_dir = _get_cli_dir()
        if cli_dir is None:
            console.print("  [yellow]⚠[/yellow]  grunt-cli не встановлений як editable, пропускаю")
        else:
            _update_repo(
                cli_dir, "grunt-cli", tag=None, branch=follow_branch, production=production
            )
            if not no_deps:
                # editable-встановлення підхоплює код і так, а нові залежності
                # CLI ставить лише перевстановлення (mise-задача install).
                key, fp = f"cli:{cli_dir}", _deps_fingerprint(cli_dir)
                status = "Встановлюю grunt-cli (mise run install)..."
                if state.fresh(key, fp):
                    console.print("  [green]✓[/green] grunt-cli: залежності без змін")
                elif run_mise(cli_dir, "install", quiet=True, status=status) and run_mise(
                    cli_dir, "run", "install", quiet=True, status=status
                ):
                    console.print("  [green]✓[/green] grunt-cli встановлено")
                    state.mark(key, fp)
                else:
                    console.print("  [yellow]⚠[/yellow]  Встановлення grunt-cli не вдалося")
            updated_something = True
        console.print()

    # ── 1a. Операційна система (лише перевірка) ────────────────────
    if (update_all or update_deps) and not skip_os:
        console.print("[bold cyan]Операційна система[/bold cyan]")
        _check_os_updates()
        console.print()

    # ── 2. Системні залежності (рантайми) ────────────────────────
    # До `mise run deps` фреймворку й додатків: інакше venv перестворить ще
    # старий uv, який не знає новішого Python (поставив би 3.15.0rc2 замість
    # 3.15.0), а `uv python upgrade` після нього вже нічого не змінить.
    if update_all or update_deps:
        console.print("[bold cyan]Системні залежності[/bold cyan]")
        _update_runtimes()
        updated_something = True
        console.print()

    # ── 3. Framework ────────────────────────────────────────────────
    # Задача фреймворку `deps` уже робить `uv sync`, `grunt app deps` і
    # `npm install` — кроки 5 і 6 тоді не дублюють їх.
    framework_deps_done = False
    # Відбиток додатків, з яким щойно відпрацювала `deps` фреймворку (None — не працювала).
    apps_fp_at_deps: str | None = None
    if update_all or update_framework:
        console.print("[bold cyan]Фреймворк[/bold cyan]")
        apps_dir = _find_apps_dir()
        framework_dir = apps_dir / "grunt" if apps_dir else None

        if framework_dir is None or not framework_dir.exists():
            console.print("  [yellow]⚠[/yellow]  Grunt framework не знайдено")
        else:
            _update_repo(
                framework_dir,
                "grunt",
                tag=tag,
                branch=follow_branch,
                production=production,
                force=force,
            )
            if not no_deps:
                key, fp = f"deps:{framework_dir}", _deps_fingerprint(framework_dir)
                if state.fresh(key, fp):
                    console.print("  [green]✓[/green] Пакети grunt: без змін")
                    framework_deps_done = True
                else:
                    result = _install_deps(framework_dir, "grunt")
                    framework_deps_done = result is True
                    if framework_deps_done:
                        apps_fp_at_deps = _deps_fingerprint(
                            *(d for d in _project_dirs() if d.name != "grunt")
                        )
                    if result is not False:
                        state.mark(key, _deps_fingerprint(framework_dir))
            updated_something = True
        console.print()

    # ── 4. Apps ─────────────────────────────────────────────────────
    if update_all or update_apps:
        console.print("[bold cyan]Додатки[/bold cyan]")
        apps_dir = _find_apps_dir()

        if apps_dir is None or not apps_dir.exists():
            console.print("  [dim]Директорію додатків не знайдено[/dim]")
        else:
            app_dirs = sorted(
                p
                for p in apps_dir.iterdir()
                if p.is_dir() and p.name != "grunt" and (p / ".git").exists()
            )

            if not app_dirs:
                console.print("  [dim]Немає додатків з git-репозиторієм для оновлення[/dim]")
            else:
                for app_dir in app_dirs:
                    _update_repo(
                        app_dir,
                        app_dir.name,
                        tag=app_tag,
                        branch=follow_branch,
                        production=production,
                        force=force,
                    )
                    if not no_deps:
                        # Без змін — мовчки: рядок «вже актуальний» уже виведено вище.
                        key, fp = f"deps:{app_dir}", _deps_fingerprint(app_dir)
                        if (
                            not state.fresh(key, fp)
                            and _install_deps(app_dir, app_dir.name) is not False
                        ):
                            state.mark(key, _deps_fingerprint(app_dir))
                    updated_something = True
        console.print()

    if cli_only:
        console.print("[bold green]✅ grunt-cli оновлено[/bold green]")
        return

    # ── 5. Python пакети ────────────────────────────────────────────
    if not skip_packages:
        console.print("[bold cyan]Python пакети[/bold cyan]")
        project = _project_dirs()
        key = f"packages:{_find_apps_dir()}"
        fp = _deps_fingerprint(*project) if project else None
        apps_fp = _deps_fingerprint(*(d for d in project if d.name != "grunt"))
        if state.fresh(key, fp):
            console.print("  [green]✓[/green] Python пакети: без змін")
        elif apps_fp_at_deps == apps_fp:
            # Додатки після `mise run deps` фреймворку не змінились — вона все й поставила.
            console.print("  [green]✓[/green] Python пакети вже встановлені (mise run deps)")
            state.mark(key, fp)
        elif _update_python_packages():
            state.mark(key, _deps_fingerprint(*_project_dirs()))
        _report_versions(py_before, versions.python_packages(helpers.get_venv_python()))
        _install_pdf_browser()
        updated_something = True
        console.print()
    else:
        console.print("[dim]Python пакети пропущено (--skip-packages)[/dim]")
        console.print()

    # ── 6. npm пакети ──────────────────────────────────────────────
    if not skip_npm:
        console.print("[bold cyan]npm пакети[/bold cyan]")
        apps_dir = _find_apps_dir()
        grunt_dir = apps_dir / "grunt" if apps_dir else None
        key = f"npm:{grunt_dir}"
        if framework_deps_done:
            console.print("  [green]✓[/green] npm пакети вже встановлені (mise run deps)")
        elif grunt_dir and grunt_dir.exists():
            if state.fresh(key, _deps_fingerprint(grunt_dir)):
                console.print("  [green]✓[/green] npm пакети: без змін")
            elif _run_npm_install(grunt_dir):
                state.mark(key, _deps_fingerprint(grunt_dir))
            updated_something = True
        else:
            console.print("  [dim]Grunt app директорія не знайдена[/dim]")
        _report_versions(npm_before, versions.npm_packages(npm_dir))
        console.print()
    else:
        console.print("[dim]npm пакети пропущено (--skip-npm)[/dim]")
        console.print()

    # ── 7. Міграція БД ──────────────────────────────────────────────
    migrated = True
    restarted = True
    backup_note: str | None = None
    # Режим обслуговування, увімкнений цим запуском: на бекап, міграції й перезапуск.
    maintenance_on = False
    # Відбиток коду рахуємо після пакетів: npm/uv могли переписати lock-файли.
    code_fp = _code_fingerprint(_project_dirs())
    # Один сайт для відбитка, копії, міграції й режиму обслуговування: --site або поточний.
    site_name = site or helpers.get_current_site_name()
    site_dir = _target_site_dir(site)
    try:
        if not skip_migrate:
            console.print("[bold cyan]Міграція БД[/bold cyan]")
            key = f"migrate:{site_dir}:{site or ''}"
            site_conf = site_dir / "grunt.site" if site_dir else None
            # Конфіг сайту — у ньому список встановлених додатків.
            fp = (
                code_fp
                and hashlib.sha256(
                    code_fp.encode()
                    + (site_conf.read_bytes() if site_conf and site_conf.is_file() else b"")
                ).hexdigest()
            )
            if state.fresh(key, fp):
                console.print("  [green]✓[/green] Код не змінився з останньої міграції — пропущено")
            else:
                maintenance_on = _maintenance("on", site_name) is True
                snapshot = _backup_before_migrate(site_name, backup)
                if snapshot is False:
                    migrated = False  # no copy - no migration
                else:
                    migrated = _run_migrations(site_name)
                    if migrated:
                        state.mark(key, fp)
                    if isinstance(snapshot, str):
                        on_site = f" --site {site_name}" if site_name else ""
                        backup_note = (
                            f"Копія бази перед міграцією: {snapshot} — відкат: "
                            f"grunt db restore {snapshot}{on_site}"
                        )
            updated_something = True
            console.print()
        else:
            console.print("[dim]Міграція БД пропущена (--skip-migrate)[/dim]")
            console.print()

        # ── 8. Перезапуск ───────────────────────────────────────────────
        if updated_something and not no_restart:
            console.print("[bold cyan]Перезапуск[/bold cyan]")
            key = f"restart:{bench}"
            fp = None
            if production and code_fp:
                fp = hashlib.sha256(f"{code_fp}\0{_runtime_fingerprint()}".encode()).hexdigest()
            if migrated and state.fresh(key, fp):
                console.print(
                    "  [green]✓[/green] Код і рантайми не змінились —"
                    " збірка й перезапуск не потрібні"
                )
            else:
                restarted = _restart_production(migrated)
                if restarted:
                    state.mark(key, fp)
            console.print()
    except KeyboardInterrupt:
        if maintenance_on or _update_mode_left(site_dir):
            _print_maintenance_left(site_name)
        raise
    # Усе вдалося — вимкнути режим, зокрема залишений минулим невдалим оновленням.
    if migrated and restarted and (maintenance_on or _update_mode_left(site_dir)):
        if _maintenance("off", site_name) is not False:
            maintenance_on = False
        console.print()
    maintenance_left = maintenance_on or _update_mode_left(site_dir)

    # ── 9. Прибирання ───────────────────────────────────────────────
    # Після перезапуску: старий Python може бути потрібен сервісам, доки вони
    # не стартували на новому.
    removed: list[str] = []
    kept: list[str] = []
    notes: list[str] = []
    if (update_all or update_deps) and not keep_old:
        console.print("[bold cyan]Прибирання[/bold cyan]")
        prune_caches = state.due("caches", _CACHE_PRUNE_EVERY)
        removed, kept, notes = _cleanup_runtimes(prune_caches)
        if prune_caches:
            state.mark("caches", time.time())
        if not removed and not kept:
            console.print("  [green]✓[/green] Старих версій рантаймів немає")
        console.print()

    # ── Фінал ───────────────────────────────────────────────────────
    if backup_note:
        console.print(f"[dim]{backup_note}[/dim]")
    if not updated_something:
        console.print("[yellow]Нічого не оновлено[/yellow]")
    elif restarted and migrated:
        if maintenance_left:  # `grunt maintenance off` itself failed
            _print_maintenance_left(site_name)
        console.print("[bold green]✅ Оновлення завершено[/bold green]")
        _print_cleanup_summary(removed, kept, notes)
        if state.skipped:
            console.print(
                "  [dim]Кроки без змін пропущено; виконати все: grunt update --full[/dim]"
            )
    else:
        if maintenance_left:
            _print_maintenance_left(site_name)
        console.print("[bold red]✗ Оновлення завершено з помилками[/bold red]")
        raise SystemExit(1)
