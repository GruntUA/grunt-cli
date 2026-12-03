"""grunt update: версії «до» і «після» — що саме змінилось."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

from grunt_cli import helpers, versions


def test_changes_name_old_and_new():
    before = {"fastapi": "0.120.1", "old-lib": "1.0", "same": "2.0"}
    after = {"fastapi": "0.121.0", "new-lib": "3.1", "same": "2.0"}
    assert versions.changes(before, after) == [
        "fastapi 0.120.1 → 0.121.0",
        "+ new-lib 3.1",
        "- old-lib 1.0",
    ]


def test_print_changes_cuts_a_long_list():
    with helpers.console.capture() as out:
        versions.print_changes([f"p{i} 1 → 2" for i in range(30)], limit=3)
    text = out.get()
    assert "p2 1 → 2" in text and "p3 1 → 2" not in text
    assert "і ще 27" in text


def test_python_packages_of_an_interpreter():
    found = versions.python_packages(sys.executable)
    assert found and found["click"]  # this environment's packages, canonical names
    assert versions.python_packages("/no/such/python") == {}  # no venv yet: empty
    with patch.object(versions, "_run", return_value=None):
        assert versions.python_packages(sys.executable) is None  # unreadable


def test_npm_packages_are_the_installed_direct_ones(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps({"dependencies": {"vue": "^3"}, "devDependencies": {"vite": "^7", "gone": "1"}})
    )
    for name, version in (("vue", "3.5.20"), ("vite", "7.1.0"), ("transitive", "9.9.9")):
        (tmp_path / "node_modules" / name).mkdir(parents=True)
        (tmp_path / "node_modules" / name / "package.json").write_text(
            json.dumps({"version": version})
        )
    assert versions.npm_packages(tmp_path) == {"vue": "3.5.20", "vite": "7.1.0"}
    assert versions.npm_packages(None) is None
    assert versions.npm_packages(tmp_path / "nowhere") is None  # no package.json


def test_project_version_static_or_from_the_release_tag(tmp_path: Path):
    import subprocess

    assert versions.project_version(tmp_path) is None
    (tmp_path / "package.json").write_text('{"version": "1.2.3"}')
    assert versions.project_version(tmp_path) == "1.2.3"

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\ndynamic = ["version"]\n')
    assert versions.project_version(tmp_path) is None  # no git, no tag: commits only

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "a")
    git("tag", "v0.28.0")
    assert versions.project_version(tmp_path) == "0.28.0"
    git("commit", "-q", "--allow-empty", "-m", "b")
    git("commit", "-q", "--allow-empty", "-m", "c")
    assert versions.project_version(tmp_path) == "0.28.0+2"

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.1.1"\n')
    assert versions.project_version(tmp_path) == "0.1.1"


def test_first_version_in_tool_output():
    assert versions.first_version("2026.12.0 linux-x64 (2026-12-01)") == "2026.12.0"
    assert versions.first_version("rclone v1.69.1\n- os/version: debian") == "1.69.1"
    assert versions.first_version("Python 3.15.0rc2") == "3.15.0rc2"
    assert versions.first_version("") is None


def test_mise_tools_reads_the_installed_versions():
    listing = json.dumps(
        {
            "node": [{"version": "26.14.0", "installed": True}],
            "uv": [{"version": "0.13.10", "installed": True}],
            "missing": [{"version": "1.0", "installed": False}],
            "unknown": [{"version": "2.0"}],  # configured, not said to be installed
        }
    )
    with patch.object(versions, "_run", return_value=listing):
        assert versions.mise_tools("mise", Path(".")) == {"node": "26.14.0", "uv": "0.13.10"}
    with patch.object(versions, "_run", return_value=None):
        assert versions.mise_tools("mise", Path(".")) is None  # unreadable, not empty
    assert versions.mise_tools(None, Path(".")) is None


def test_step_line():
    assert versions.step_line("mise", "2026.11.1", "2026.12.0") == "mise 2026.11.1 → 2026.12.0"
    assert versions.step_line("mise", "2026.12.0", "2026.12.0") == "mise: вже 2026.12.0"
    assert versions.step_line("mise", None, "2026.12.0") == "mise 2026.12.0"  # was unknown
    assert versions.step_line("mise", None, None) == "mise оновлено"


def test_live_stage_shows_in_the_spinner_and_kept_lines_after(capsys):
    script = (
        "import sys;"
        "print('[1/4] Infrastructure tables');"
        "print('noise');"
        "print('  hrm: 0.5.0 → 0.6.0');"
        "print('2026-12-03T07:00:00Z [info     ] x.y', file=sys.stderr)"
    )
    updates: list[str] = []

    class Spinner:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def update(self, text):
            updates.append(text)

    with patch.object(helpers.console, "status", lambda *a, **k: Spinner()):
        code = helpers.run_captured(
            [sys.executable, "-c", script],
            status="Застосовую міграції:",
            live=re.compile(r"^\[\d+/\d+\]"),
            keep=re.compile(r"^[\w.-]+: \S+ → \S+$"),
        )
    assert code == 0
    assert updates == ["[dim]Застосовую міграції: [1/4] Infrastructure tables[/dim]"]
    out = capsys.readouterr().out
    assert "hrm: 0.5.0 → 0.6.0" in out and "noise" not in out


def test_repo_line_names_the_versions(tmp_path: Path):
    from grunt_cli.commands import update

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "hrm"\nversion = "0.6.0"\n')
    with helpers.console.capture() as out:
        update._report_change(tmp_path, "hrm", "a1b2c3d", "e4f5a6b", old_version="0.5.0")
        update._report_change(tmp_path, "hrm", "a1b2c3d", "e4f5a6b", old_version="0.6.0")
        update._report_change(tmp_path, "hrm", "e4f5a6b", "e4f5a6b")
    lines = [" ".join(line.split()) for line in out.get().splitlines()]
    assert lines == [
        "✓ hrm: оновлено 0.5.0 → 0.6.0 (a1b2c3d → e4f5a6b)",
        "✓ hrm: оновлено 0.6.0 (a1b2c3d → e4f5a6b)",
        "✓ hrm: вже актуальний 0.6.0 (e4f5a6b)",
    ]


def test_runtime_step_names_the_versions():
    from grunt_cli.commands import update

    seen = iter(["mise 2026.11.1", "mise 2026.12.0"])
    with (
        patch.object(versions, "_run", lambda *a, **k: next(seen)),
        helpers.console.capture() as out,
    ):
        assert update._step([sys.executable, "-c", "pass"], "mise", version=["mise", "-V"])
    assert "mise 2026.11.1 → 2026.12.0" in out.get()


def test_an_unreadable_snapshot_reports_nothing():
    """Not «every package removed» when the after-probe failed."""
    from grunt_cli.commands import update

    with helpers.console.capture() as out:
        update._report_versions({"fastapi": "0.120.1"}, None)
        update._report_versions(None, {"fastapi": "0.121.0"})
    assert out.get() == ""
    with helpers.console.capture() as out:
        update._report_versions({"fastapi": "0.120.1"}, {"fastapi": "0.121.0"})
    assert "fastapi 0.120.1 → 0.121.0" in out.get()


def test_an_interrupted_stream_stops_the_child(tmp_path: Path):
    """Ctrl+C while the output streams: the child is killed and reaped, not left running."""
    started = tmp_path / "pid"
    script = (
        "import os, time, pathlib;"
        f"pathlib.Path({str(started)!r}).write_text(str(os.getpid()));"
        "print('[1/4] working', flush=True); time.sleep(60)"
    )

    class Spinner:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def update(self, text):
            raise KeyboardInterrupt  # the user pressed Ctrl+C at the first stage

    import os

    with patch.object(helpers.console, "status", lambda *a, **k: Spinner()):
        try:
            helpers.run_streamed(
                [sys.executable, "-c", script], status="x", live=re.compile(r"^\[")
            )
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("the interrupt must propagate")
    pid = int(started.read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return  # gone
    raise AssertionError(f"child {pid} still running")
