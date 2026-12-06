"""Read-only install prefix: projectM manager state and undo snapshots (A-P2-13).

An rpm/deb prefix or an all-users Windows install is not writable by a normal
user, so ``runtime/projectm/preset_manager_state.json`` and its ``states/``
undo snapshots could not be saved.  They now follow core's
``resolve_writable_path``: exactly today's path on a writable root, core's
per-user state folder otherwise, and the shipped legacy state file is read in
place rather than copied there.  The fake prefix is a 0555 directory under
pytest's basetemp; the per-user folder is pointed there through
``XDG_STATE_HOME``.  No GL, no native library: methods run on a bare instance.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import projectm_effect as pm  # noqa: E402

from unicornviz import paths as core_paths  # noqa: E402

_REL = Path('runtime') / 'projectm' / 'preset_manager_state.json'


@pytest.fixture
def state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / 'state'
    monkeypatch.setenv('XDG_STATE_HOME', str(state))
    monkeypatch.setattr(sys, 'platform', 'linux')
    return state / 'unicorn-viz'


def _point_roots(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(core_paths, 'APP_ROOT', root)
    monkeypatch.setattr(pm, 'APP_ROOT', root)


@pytest.fixture
def writable_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_home: Path):
    root = tmp_path / 'checkout'
    root.mkdir()
    _point_roots(monkeypatch, root)
    return root, state_home


@pytest.fixture
def read_only_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_home: Path):
    if os.name != 'posix' or os.geteuid() == 0:
        pytest.skip('needs POSIX permissions and a non-root user')
    prefix = tmp_path / 'opt-unicorn-viz'
    prefix.mkdir()
    prefix.chmod(0o555)
    _point_roots(monkeypatch, prefix)
    yield prefix, state_home
    prefix.chmod(0o755)


def _bare(legacy: Path) -> pm.ProjectMEffect:
    effect = object.__new__(pm.ProjectMEffect)
    effect._disabled_presets = set()
    effect._deleted_presets = set()
    effect._legacy_preset_state_file = lambda: legacy
    return effect


def test_writable_root_resolves_exactly_as_before(writable_root, tmp_path) -> None:
    root, state = writable_root
    effect = _bare(tmp_path / 'no-legacy.json')
    assert str(effect._runtime_preset_state_file()) == str(root / _REL)
    assert effect._preset_states_dir() == root / 'runtime' / 'projectm' / 'states'
    assert not (root / 'runtime').exists()     # resolving creates nothing
    assert not state.exists()


def test_writable_root_still_migrates_legacy_state(writable_root, tmp_path) -> None:
    root, _state = writable_root
    legacy = tmp_path / 'legacy.json'
    legacy.write_text(json.dumps({'version': 1, 'disabled_presets': ['a.milk']}),
                      encoding='utf-8')
    _bare(legacy)._migrate_legacy_state_if_needed()
    assert (root / _REL).is_file()


def test_read_only_root_falls_back_to_user_dir(read_only_root, tmp_path) -> None:
    prefix, state = read_only_root
    effect = _bare(tmp_path / 'no-legacy.json')
    assert effect._runtime_preset_state_file() == state / _REL
    assert effect._preset_states_dir() == state / 'runtime' / 'projectm' / 'states'
    assert not state.exists()                  # nothing created early
    effect._disabled_presets = {'x.milk'}
    effect._save_preset_state()
    assert json.loads((state / _REL).read_text(encoding='utf-8'))['disabled_presets'] == ['x.milk']
    assert not (prefix / 'runtime').exists()


def test_read_only_root_reads_legacy_in_place_without_copying(read_only_root,
                                                              tmp_path) -> None:
    _prefix, state = read_only_root
    legacy = tmp_path / 'legacy.json'
    legacy.write_text(json.dumps({'version': 1, 'disabled_presets': ['a.milk']}),
                      encoding='utf-8')
    effect = _bare(legacy)
    effect._load_preset_state()
    assert effect._disabled_presets == {'a.milk'}
    assert not state.exists()                  # not migrated into the user folder


def test_older_core_without_helper_keeps_todays_path(read_only_root, tmp_path,
                                                     monkeypatch) -> None:
    prefix, _state = read_only_root
    monkeypatch.setattr(pm, '_resolve_writable_path', None)
    assert _bare(tmp_path / 'x.json')._runtime_preset_state_file() == prefix / _REL
