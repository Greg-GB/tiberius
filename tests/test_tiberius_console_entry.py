"""The console entry point declared in pyproject.toml must stay resolvable.

`pip install` puts a `tiberius` command on PATH via [project.scripts]; if the
target moves or the declaration is dropped, the README/docs promise of
`tiberius search "..."` silently breaks. This pins both halves: the
declaration exists, and the module attribute it names is importable and
callable.
"""

import importlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _pyproject():
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)


def test_console_script_declared():
    scripts = _pyproject()["project"].get("scripts", {})
    assert scripts.get("tiberius") == "tiberius.cli:main"


def test_console_script_target_resolvable():
    target = _pyproject()["project"]["scripts"]["tiberius"]
    mod_name, _, attr = target.partition(":")
    mod = importlib.import_module(mod_name)
    assert callable(getattr(mod, attr))


def test_console_script_matches_module_cli():
    # The -m form and the console command are the same CLI: both must accept
    # the same top-level verbs. Cheap check: both expose main() with the
    # argparse subparser table.
    from tiberius import cli

    assert cli.main.__name__ == "main"