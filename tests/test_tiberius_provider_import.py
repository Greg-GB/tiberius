"""Provider import smoke: provider.py wires against Hermes core names.

provider.py's only top-level Hermes imports are four modules —
``agent.memory_provider``, ``tools.registry``, ``utils``,
``hermes_cli.config`` (everything else Hermes-side is function-local). This
test stubs those four in a SUBPROCESS, bootstraps the repo as
``hermes_plugin_tiberius`` exactly like tests/conftest.py does, and asserts
the provider class + its public surface resolve through the package's PEP
562 ``__getattr__``. Import-level only — behavioral coverage stays with the
Hermes-environment tests.

Why a subprocess: ``__init__.py`` caches provider attributes in package
globals on first access; an in-process stub import would poison later tests
in a real Hermes environment. A subprocess keeps the stubs contained.

Deliberately NOT in conftest's _HERMES_ONLY_TESTS: it must run (and pass)
in bare CI — that's the point of the smoke test.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = r"""
import importlib.util
import sys
import types

REPO = sys.argv[1]

# --- stub the four top-level Hermes imports of provider.py ---
for _pkg in ("agent", "tools", "hermes_cli"):
    _m = types.ModuleType(_pkg)
    _m.__path__ = []  # package marker: submodule imports must resolve
    sys.modules[_pkg] = _m

_mp = types.ModuleType("agent.memory_provider")


class MemoryProvider:
    def __init__(self, *args, **kwargs):
        pass


_mp.MemoryProvider = MemoryProvider
sys.modules["agent.memory_provider"] = _mp
sys.modules["agent"].memory_provider = _mp

_tr = types.ModuleType("tools.registry")
_tr.tool_error = lambda message, **kw: {"error": message}
sys.modules["tools.registry"] = _tr
sys.modules["tools"].registry = _tr

_ut = types.ModuleType("utils")
_ut.is_truthy_value = lambda value: bool(value)
sys.modules["utils"] = _ut

_hc = types.ModuleType("hermes_cli.config")
_hc.cfg_get = lambda *a, **kw: None
sys.modules["hermes_cli.config"] = _hc
sys.modules["hermes_cli"].config = _hc

# --- bootstrap the repo as its test package name (same as tests/conftest.py) ---
_spec = importlib.util.spec_from_file_location(
    "hermes_plugin_tiberius", REPO + "/__init__.py",
    submodule_search_locations=[REPO],
)
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["hermes_plugin_tiberius"] = _pkg
_spec.loader.exec_module(_pkg)

# PEP 562 __getattr__ fires here -> imports provider against the stubs
_cls = _pkg.TiberiusMemoryProvider
assert issubclass(_cls, MemoryProvider), _cls.__mro__
for _meth in ("name", "initialize", "prefetch", "handle_tool_call",
              "get_tool_schemas", "shutdown"):
    assert hasattr(_cls, _meth), _meth
print("SMOKE OK")
"""


def test_provider_imports_against_stubbed_hermes():
    """provider.py imports + exposes its surface with only the four Hermes
    stubs — catches import-level and wiring regressions in bare CI."""
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"smoke failed:\n{proc.stderr}"
    assert "SMOKE OK" in proc.stdout