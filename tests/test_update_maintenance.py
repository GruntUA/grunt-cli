"""``grunt update`` and the framework's maintenance mode: on for the backup, the
migrations and the restart; left on when any of them fails."""

import json
import subprocess
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from grunt_cli.main import cli

SITE = "mlt.site"


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """A production bench (one web service) with one site."""
    bench = tmp_path / "mlt_prod"
    (bench / "apps" / "grunt").mkdir(parents=True)
    site = bench / "sites" / SITE
    site.mkdir(parents=True)
    (site / "grunt.site").write_text("{}")
    (bench / "sites" / "currentsite.txt").write_text(SITE)
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    (systemd / "mlt_prod-web.service").write_text("")
    monkeypatch.setattr("grunt_cli.commands.restart.SYSTEMD_DIR", systemd)
    monkeypatch.chdir(bench)
    # A git repo: the code fingerprint (unchanged code - no migration) needs one.
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(bench / "apps" / "grunt")]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "a"], check=True)
    return bench


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def calls():
    return []


def _delegate(calls, code=0, off_code=None):
    def venv_delegate(*args, **kwargs):
        if args[0] == "maintenance":
            calls.append(f"maintenance {args[1]}")
            assert "--source" in args and "update" in args
            assert kwargs.get("site") == SITE
            return off_code if args[1] == "off" and off_code is not None else code
        calls.append(" ".join(args))
        return 0

    return venv_delegate


def _run(runner, calls, *args, migrate=True, restart=True, delegate_code=0, off_code=None):
    def backup(site, wanted):
        calls.append("backup")
        return None

    def migrations(site):
        calls.append("migrate")
        return migrate

    def restart_units(units):
        calls.append("restart")
        if isinstance(restart, BaseException):
            raise restart
        return restart

    with (
        patch("grunt_cli.commands.update._update_python_packages"),
        patch("grunt_cli.commands.update._run_npm_install"),
        patch("grunt_cli.commands.update._update_runtimes"),
        patch("grunt_cli.commands.update._get_cli_dir", return_value=None),
        patch("grunt_cli.commands.update._git_pull", return_value=True),
        patch("grunt_cli.commands.update.run_mise", return_value=True),
        patch("grunt_cli.commands.update._backup_before_migrate", backup),
        patch("grunt_cli.commands.update._run_migrations", migrations),
        patch("grunt_cli.commands.update.restart_units", restart_units),
        patch("grunt_cli.commands.update.venv_delegate", _delegate(calls, delegate_code, off_code)),
    ):
        return runner.invoke(cli, ["update", "--framework", "--no-deps", *args])


def _flag(bench, source="update"):
    path = bench / "sites" / SITE / "maintenance.json"
    path.write_text(json.dumps({"enabled_at": "t", "message": "", "source": source, "by": "cli"}))
    return path


def test_update_turns_on_before_backup_and_off_after_restart(runner, bench, calls):
    result = _run(runner, calls)

    assert result.exit_code == 0, result.output
    assert calls == ["maintenance on", "backup", "migrate", "restart", "maintenance off"]


def test_failed_migration_leaves_mode_on_and_prints_hint(runner, bench, calls):
    result = _run(runner, calls, migrate=False)

    assert result.exit_code != 0
    assert "maintenance off" not in calls
    assert "grunt maintenance off" in " ".join(result.output.split())


def test_failed_restart_leaves_mode_on(runner, bench, calls):
    result = _run(runner, calls, restart=False)

    assert result.exit_code != 0
    assert calls[-1] == "restart"
    assert "grunt maintenance off" in " ".join(result.output.split())


def test_skipped_migration_clears_leftover_update_mode(runner, bench, calls):
    assert _run(runner, calls).exit_code == 0  # migrates; the next run has nothing to do
    calls.clear()
    _flag(bench)  # left by an earlier failed run

    result = _run(runner, calls)

    assert result.exit_code == 0, result.output
    assert "Код не змінився" in result.output
    assert calls == ["maintenance off"]


def test_skipped_migration_without_flag_does_not_call_framework(runner, bench, calls):
    assert _run(runner, calls).exit_code == 0
    calls.clear()

    assert _run(runner, calls).exit_code == 0
    assert calls == []


def test_old_framework_without_command_is_skipped(runner, bench, calls):
    result = _run(runner, calls, delegate_code=2)  # click: no such command

    assert result.exit_code == 0, result.output
    assert "Режим обслуговування недоступний" in result.output
    assert calls == ["maintenance on", "backup", "migrate", "restart"]


def test_interrupt_leaves_mode_on(runner, bench, calls):
    result = _run(runner, calls, restart=KeyboardInterrupt())

    assert "maintenance off" not in calls
    assert "grunt maintenance off" in " ".join(result.output.split())


def test_skip_migrate_does_not_turn_mode_on(runner, bench, calls):
    result = _run(runner, calls, "--skip-migrate")

    assert result.exit_code == 0, result.output
    assert "maintenance on" not in calls


def test_failed_off_after_success_prints_hint(runner, bench, calls):
    result = _run(runner, calls, off_code=1)

    assert result.exit_code == 0, result.output
    assert calls[-1] == "maintenance off"
    assert "лишився увімкненим" in " ".join(result.output.split())
