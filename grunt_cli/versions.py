"""Версії «до» і «після» для grunt update: що саме змінилось, а не лише «оновлено».

Знімок — ``{назва: версія}``; :func:`changes` порівнює два знімки
й дає рядки ``назва 1.0 → 1.1``, ``+ назва 2.0`` (нове), ``- назва 1.0`` (прибране).
Знімки не падають: знімок, який не вдалося зняти, — None (тоді зміни не
показуємо: інакше «до» або «після» виглядало б порожнім середовищем).
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

from rich.markup import escape

from grunt_cli.helpers import console

# Скільки рядків змін показувати в одному розділі, решта — «і ще N».
LIMIT = 25

_NPM_DEP_KEYS = ("dependencies", "devDependencies", "optionalDependencies")

# Імена всіх пакетів середовища з їхніми версіями — у тому ж Python, що й venv.
_PY_LIST = (
    "import json, importlib.metadata as m;"
    "print(json.dumps({d.metadata['Name']: d.version for d in m.distributions()"
    " if d.metadata['Name']}))"
)


def _norm(name: str) -> str:
    """Назва пакета Python у канонічній формі (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _run(cmd: list[str], cwd: Path | None = None) -> str | None:
    try:
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def python_packages(python: str | Path | None) -> dict[str, str] | None:
    """Пакети середовища, якому належить інтерпретатор *python* (venv проєкту).

    Venv ще немає — ``{}`` (порожнє середовище); не вдалося прочитати — None.
    """
    if not python or not Path(python).exists():
        return {}
    out = _run([str(python), "-c", _PY_LIST])
    if out is None:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return {_norm(name): str(version) for name, version in data.items()}


def npm_packages(app_dir: Path | None) -> dict[str, str] | None:
    """Прямі npm-залежності з package.json — версії, які справді лежать у node_modules.

    Без package.json — None; ще не встановлене (немає node_modules) — пропущене.
    """
    if app_dir is None:
        return None
    try:
        manifest = json.loads((app_dir / "package.json").read_text())
    except (OSError, ValueError):
        return None
    names = {name for key in _NPM_DEP_KEYS for name in manifest.get(key) or {}}
    versions = {}
    for name in names:
        try:
            installed = json.loads((app_dir / "node_modules" / name / "package.json").read_text())
        except (OSError, ValueError):
            continue
        if version := installed.get("version"):
            versions[name] = str(version)
    return versions


def project_version(path: Path) -> str | None:
    """Версія репозиторію.

    \b
    ``[project].version`` з pyproject.toml              статична версія
    ``git describe`` за тегом vX.Y.Z                    динамічна (hatch-vcs):
        ``0.28.0`` на самому тезі, ``0.28.0+8`` — на 8 комітів далі
    ``version`` з package.json                          репозиторій без pyproject.toml
    None — тегів ще немає: тоді видно лише коміти.
    """
    pyproject = path / "pyproject.toml"
    if pyproject.exists():
        try:
            with pyproject.open("rb") as f:
                project = tomllib.load(f).get("project", {})
        except (OSError, tomllib.TOMLDecodeError):
            project = {}
        if version := project.get("version"):
            return str(version)
        described = _run(["git", "describe", "--tags", "--match", "v[0-9]*"], cwd=path)
        m = re.match(r"v(\S+?)(?:-(\d+)-g[0-9a-f]+)?$", (described or "").strip())
        if not m:
            return None
        return f"{m.group(1)}+{m.group(2)}" if m.group(2) else m.group(1)
    try:
        return json.loads((path / "package.json").read_text()).get("version") or None
    except (OSError, ValueError):
        return None


def first_version(text: str | None) -> str | None:
    """Перше схоже на версію у виводі ``--version``: ``2026.11.3``, ``v1.69.1``, ``3.15.0rc2``."""
    m = re.search(r"v?(\d+\.\d+(?:\.\d+)?(?:[-.+]?[0-9A-Za-z]+)*)", text or "")
    return m.group(1) if m else None


def tool_version(cmd: list[str]) -> str | None:
    """Версія інструмента з виводу його ``--version`` / ``version``."""
    return first_version(_run(cmd))


def mise_tools(mise: str | None, cwd: Path | None) -> dict[str, str] | None:
    """Рантайми з mise.toml у *cwd* (node, uv …) — встановлені зараз версії.

    Налаштований, але ще не встановлений рантайм у знімок не входить: його
    встановлення тоді видно як ``+ node 26.14.0``. Не вдалося прочитати — None.
    """
    if not mise or cwd is None:
        return None
    out = _run([mise, "ls", "--current", "--json"], cwd=cwd)
    if out is None:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    tools = {}
    for tool, entries in data.items():
        versions = [e.get("version") for e in entries if e.get("installed") is True]
        if versions and versions[0]:
            tools[tool] = str(versions[0])
    return tools


def changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Рядки змін між двома знімками, за назвою."""
    lines = []
    for name in sorted(before.keys() | after.keys()):
        was, now = before.get(name), after.get(name)
        if was == now:
            continue
        if was is None:
            lines.append(f"+ {name} {now}")
        elif now is None:
            lines.append(f"- {name} {was}")
        else:
            lines.append(f"{name} {was} → {now}")
    return lines


def print_changes(lines: list[str], limit: int = LIMIT) -> None:
    """Вивести зміни під рядком розділу; забагато — перші *limit* і «і ще N»."""
    for line in lines[:limit]:
        console.print(f"    [cyan]{escape(line)}[/cyan]", highlight=False)
    if len(lines) > limit:
        console.print(f"    [dim]і ще {len(lines) - limit}[/dim]")


def step_line(label: str, was: str | None, now: str | None) -> str:
    """Рядок кроку: ``mise 2026.11.1 → 2026.11.3``, ``mise: вже 2026.11.3`` (та сама);
    попередня невідома — ``mise 2026.11.3``; обидві — ``mise оновлено``."""
    if was and now and was != now:
        return f"{label} {was} → {now}"
    if now and was == now:
        return f"{label}: вже {now}"
    if now:
        return f"{label} {now}"
    return f"{label} оновлено"
