"""``grunt update`` checks the project and the site before it changes anything."""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from grunt_cli.main import cli

SITE = "mlt.site"


def _bench(tmp_path, *, current=True):
    (tmp_path / "apps" / "grunt").mkdir(parents=True)
    site = tmp_path / "sites" / SITE
    site.mkdir(parents=True)
    (site / "grunt.site").write_text("{}")
    if current:
        (tmp_path / "sites" / "currentsite.txt").write_text(SITE)


def _run(*args):
    """Run the update; also return the steps that were reached."""
    steps = []

    def step(name, result=None):
        return lambda *a, **kw: steps.append(name) or result

    module = "grunt_cli.commands.update."
    with (
        patch(module + "_get_cli_dir", return_value=None),
        patch(module + "_prefetch", step("fetch")),
        patch(module + "_check_os_updates", step("os")),
        patch(module + "_update_runtimes", step("runtimes")),
        patch(module + "_update_repo", step("repo")),
        patch(module + "_update_python_packages", step("packages")),
        patch(module + "_install_pdf_browser", step("browser")),
        patch(module + "_run_npm_install", step("npm")),
        patch(module + "_maintenance", step("maintenance")),
        patch(module + "_backup_before_migrate", step("backup")),
        patch(module + "venv_delegate", step("migrate", 0)),
        patch(module + "_restart_production", step("restart", True)),
        patch(module + "_cleanup_runtimes", step("cleanup", ([], [], []))),
    ):
        result = CliRunner().invoke(cli, ["update", "--no-deps", *args])
    return result, steps


@pytest.mark.parametrize("args", [(), ("framework",), ("apps",), ("deps",), ("--skip-migrate",)])
def test_outside_a_project_nothing_runs(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    result, steps = _run(*args)
    assert result.exit_code == 1
    assert "Проєкт Grunt не знайдено" in result.output
    assert "grunt update cli" in result.output
    assert steps == []


def test_cli_only_works_outside_a_project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result, _ = _run("cli")
    assert result.exit_code == 0, result.output


def test_no_current_site_nothing_runs(tmp_path, monkeypatch):
    _bench(tmp_path, current=False)
    monkeypatch.chdir(tmp_path)
    result, steps = _run()
    assert result.exit_code == 1
    assert "Сайт не знайдено" in result.output and "--site" in result.output
    assert steps == []


def test_unknown_site_nothing_runs(tmp_path, monkeypatch):
    _bench(tmp_path)
    monkeypatch.chdir(tmp_path)
    result, steps = _run("--site", "typo.site")
    assert result.exit_code == 1
    assert "Сайт не знайдено: typo.site" in result.output
    assert steps == []


def test_explicit_site_in_a_project_without_sites_dir(tmp_path, monkeypatch):
    """The site is the project root itself: only its own name is a valid --site."""
    root = tmp_path / SITE
    (root / "apps" / "grunt").mkdir(parents=True)
    (root / "grunt.site").write_text("{}")
    monkeypatch.chdir(root)

    result, steps = _run("--site", "typo.site")
    assert result.exit_code == 1
    assert "Сайт не знайдено: typo.site" in result.output
    assert steps == []

    for args in ((), ("--site", SITE)):
        result, steps = _run(*args)
        assert result.exit_code == 0, result.output
        assert "migrate" in steps


@pytest.mark.parametrize(
    ("current", "args", "migrates"),
    [(True, (), True), (False, ("--site", SITE), True), (False, ("--skip-migrate",), False)],
)
def test_valid_project_is_updated(tmp_path, monkeypatch, current, args, migrates):
    _bench(tmp_path, current=current)
    monkeypatch.chdir(tmp_path)
    result, steps = _run(*args)
    assert result.exit_code == 0, result.output
    assert "repo" in steps
    assert ("migrate" in steps) is migrates
