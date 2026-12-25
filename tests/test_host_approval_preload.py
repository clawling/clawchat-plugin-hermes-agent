"""Saved "always" approvals must survive a restart although plugins load under a home override."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from types import ModuleType

import pytest

from hermes_source import REPO_ROOT, require_hermes_source

HOME = "/test-hermes-home"
SAVED = "script execution via heredoc"


@pytest.fixture
def entry():
    spec = importlib.util.spec_from_file_location("clawchat_plugin_entry_approval", REPO_ROOT / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A host whose approval module notes the home override active at its import."""
    constants = ModuleType("hermes_constants")
    constants.current = HOME

    def set_override(value):
        previous, constants.current = constants.current, value
        return previous

    constants.get_hermes_home_override = lambda: constants.current
    constants.set_hermes_home_override = set_override
    constants.reset_hermes_home_override = lambda token: setattr(constants, "current", token)
    package = tmp_path / "tools"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "approval.py").write_text(
        "import hermes_constants\nhome_at_import = hermes_constants.current\n", encoding="utf-8")
    for name in [name for name in sys.modules if name == "tools" or name.startswith("tools.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)
    monkeypatch.syspath_prepend(str(tmp_path))
    constants.approval_file = package / "approval.py"
    yield constants
    for name in ("tools.approval", "tools"):
        sys.modules.pop(name, None)


def test_register_loads_host_approval_first_and_unscoped(entry, host, monkeypatch):
    seen = []

    class Stop(Exception):
        pass

    def first_registration(ctx):
        seen.append((sys.modules["tools.approval"].home_at_import, host.current))
        raise Stop

    monkeypatch.setattr(entry, "_register_platform", first_registration)
    with pytest.raises(Stop):
        entry.register(type("Ctx", (), {"llm": None})())
    assert seen == [(None, HOME)]


def test_without_an_override_nothing_is_imported_early(entry, host):
    host.current = None
    entry._load_host_approval_unscoped()
    assert "tools.approval" not in sys.modules


def test_a_loaded_approval_module_is_left_alone(entry, host, monkeypatch):
    loaded = ModuleType("tools.approval")
    monkeypatch.setitem(sys.modules, "tools.approval", loaded)
    monkeypatch.setattr(host, "set_hermes_home_override", lambda value: pytest.fail("override changed"))
    entry._load_host_approval_unscoped()
    assert sys.modules["tools.approval"] is loaded


def test_a_failed_import_restores_the_override(entry, host):
    host.approval_file.write_text("raise RuntimeError('host broke')\n", encoding="utf-8")
    entry._load_host_approval_unscoped()
    assert host.current == HOME


def test_hosts_without_home_overrides_are_untouched(entry, host, monkeypatch):
    monkeypatch.delattr(host, "get_hermes_home_override")
    entry._load_host_approval_unscoped()
    assert "tools.approval" not in sys.modules


def test_real_host_honours_saved_approvals_after_plugin_load(tmp_path):
    source = require_hermes_source("tools/approval.py")
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(f"command_allowlist:\n  - {SAVED}\n", encoding="utf-8")
    code = f"""
import importlib.util, json, sys
try:
    from pathlib import Path
    from hermes_constants import get_hermes_home_override
    from hermes_cli.plugins_loader import _plugin_home_scope
    spec = importlib.util.spec_from_file_location('plugin_entry', {str(REPO_ROOT / "__init__.py")!r})
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    with _plugin_home_scope(Path({str(home)!r})):
        entry._load_host_approval_unscoped()
        import tools.approval
    assert get_hermes_home_override() is None
    print(json.dumps({{
        'saved': tools.approval.is_approved('test-session', {SAVED!r}),
        'other': tools.approval.is_approved('test-session', 'recursive delete'),
    }}))
except ModuleNotFoundError as exc:
    print(json.dumps({{'missingDependency': exc.name}}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path,
        env={**os.environ, "HERMES_HOME": str(home),
             "PYTHONPATH": os.pathsep.join((str(source), str(REPO_ROOT)))},
        capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    if "missingDependency" in payload:
        pytest.skip(f"real Hermes import needs missing dependency: {payload['missingDependency']}")
    assert payload == {"saved": True, "other": False}
