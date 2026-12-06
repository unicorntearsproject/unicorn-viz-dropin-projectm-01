"""Audit 2026-11-26 P2-20: confirmation for destructive manager keys, and
an undo that really undoes the bulk move.

- One Shift+Delete unlinked a preset, one Delete in Quarantined deleted for
  good and one Shift+Q moved a whole category out of presets/, all without a
  second look.  ``confirm_destructive`` is the two-press gate the key
  handler asks first: press, SURE?, press again.
- Ctrl+Z after a Shift+Q restored the manager state but left the files in
  quarantine/ ("files back in presets/: 0").  Shift+Q now writes an undo
  snapshot that records its moves; undo renames the files back (redo moves
  them again) and refuses, changing nothing, when it cannot.

Filesystem tests run on a throwaway preset tree under pytest's basetemp;
nothing outside it is touched.  No GL, no native library.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import projectm_effect as pm  # noqa: E402

DISABLED = pm.ProjectMEffect.DISABLED_CATEGORY
EXCLUDED = pm.ProjectMEffect.EXCLUDED_CATEGORY


class _Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(pm.ProjectMEffect, '_clock', c)
    return c


@pytest.fixture()
def tree(monkeypatch, tmp_path):
    """A drop-in root with presets/ and quarantine/, runtime state beside it."""
    root = tmp_path / 'dropin'
    (root / 'presets').mkdir(parents=True)
    monkeypatch.setattr(pm.ProjectMEffect, '_dropin_root', staticmethod(lambda: root))
    monkeypatch.setattr(pm.ProjectMEffect, '_runtime_preset_state_file',
                        lambda self: tmp_path / 'runtime' / 'projectm' / 'state.json')
    return root


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'preset {path.name}', encoding='utf-8')
    return path


def _effect() -> pm.ProjectMEffect:
    e = pm.ProjectMEffect.__new__(pm.ProjectMEffect)
    e._deleted_presets = set()
    e._disabled_presets = set()
    e._preset_catalog = []
    e._preset_paths = []
    e._excluded_presets_cache = None
    e._bridge = None
    e._preview_load_due = None
    e.config = {}
    e._save_preset_state = lambda: None
    e.refresh_preset_catalog = lambda *a, **k: None
    e.rescan_preset_files = lambda: None
    return e


def _item(path: Path, enabled: bool) -> pm._PresetCatalogItem:
    return pm._PresetCatalogItem(path=path, display_name=path.stem, pack_name='pack',
                                 category_path=('Cat',), tags=(), enabled=enabled)


def _disabled_setup(root: Path):
    on = _write(root / 'presets' / 'pack' / 'on.milk')
    off = [_write(root / 'presets' / 'pack' / f'off_{c}.milk') for c in 'ab']
    e = _effect()
    e._preset_catalog = [_item(on, True)] + [_item(p, False) for p in off]
    e._disabled_presets = {str(p.resolve()) for p in off}
    return e, on, off


def _states(root: Path, family: str) -> list[Path]:
    return sorted((root.parent / 'runtime' / 'projectm' / 'states').glob(f'{family}-*.json'))


# ------------------------------------------------------------- confirmation

def test_first_press_arms_and_second_press_confirms(clock) -> None:
    e = _effect()
    assert e.destructive_prompt() is None
    assert e.confirm_destructive('hard-delete', '/p/pack/x.milk') is False
    assert e.destructive_prompt().startswith('SURE? HARD-DELETE x')
    clock.now += 1.0
    assert e.confirm_destructive('hard-delete', '/p/pack/x.milk') is True
    assert e.destructive_prompt() is None
    # Confirming disarms: a third press starts over.
    assert e.confirm_destructive('hard-delete', '/p/pack/x.milk') is False


def test_auto_repeat_never_confirms_and_keeps_the_arm(clock) -> None:
    e = _effect()
    assert e.confirm_destructive('quarantine-category', DISABLED) is False
    for _ in range(30):                       # a held key
        clock.now += 0.03
        assert e.confirm_destructive('quarantine-category', DISABLED, repeat=True) is False
    assert DISABLED in e.destructive_prompt()
    assert e.confirm_destructive('quarantine-category', DISABLED) is True


def test_repeat_alone_cannot_arm(clock) -> None:
    e = _effect()
    assert e.confirm_destructive('hard-delete', '/p/x.milk', repeat=True) is False
    assert e.destructive_prompt() is None


def test_window_expiry_rearms_instead_of_confirming(clock) -> None:
    e = _effect()
    e.confirm_destructive('hard-delete', '/p/x.milk')
    clock.now += e.CONFIRM_WINDOW_S + 0.01
    assert e.destructive_prompt() is None
    assert e.confirm_destructive('hard-delete', '/p/x.milk') is False
    assert e.confirm_destructive('hard-delete', '/p/x.milk') is True


@pytest.mark.parametrize('second', [
    ('hard-delete', '/p/other.milk'),          # selection moved
    ('delete-quarantined', '/p/x.milk'),       # another action
])
def test_a_different_press_rearms_for_that_one(clock, second) -> None:
    e = _effect()
    e.confirm_destructive('hard-delete', '/p/x.milk')
    assert e.confirm_destructive(*second) is False
    assert e.confirm_destructive('hard-delete', '/p/x.milk') is False


def test_cancel_and_closing_the_manager_disarm(clock) -> None:
    e = _effect()
    e.confirm_destructive('hard-delete', '/p/x.milk')
    e.cancel_destructive()
    assert e.confirm_destructive('hard-delete', '/p/x.milk') is False
    e._manager_preview_active = True
    e.set_manager_preview_active(False)
    assert e.destructive_prompt() is None
    assert e.confirm_destructive('hard-delete', '/p/x.milk') is False


# -------------------------------------------------- undo moves files back

def test_undo_of_shift_q_moves_the_files_back_and_redo_moves_them_again(tree) -> None:
    e, on, off = _disabled_setup(tree)
    before_disabled = set(e._disabled_presets)

    assert e.quarantine_category(DISABLED) == 2
    moved = [tree / 'quarantine' / 'pack' / p.name for p in off]
    assert all(m.is_file() for m in moved) and not any(p.exists() for p in off)

    assert e.undo_last_bulk_state_change().startswith('quarantine-category')
    assert all(p.is_file() for p in off), 'undo must move the files back to presets/'
    assert not any(m.exists() for m in moved)
    assert e._disabled_presets == before_disabled
    assert e._deleted_presets == set()
    assert on.is_file()

    assert e.redo_last_bulk_state_change() is not None
    assert all(m.is_file() for m in moved) and not any(p.exists() for p in off)
    assert {str(p.resolve()) for p in off} <= e._deleted_presets

    assert e.undo_last_bulk_state_change() is not None
    assert all(p.is_file() for p in off)
    assert [p.read_text(encoding='utf-8') for p in off] == [f'preset {p.name}' for p in off]


def test_undo_of_shift_q_on_excluded_restores_the_exclusion_entries(tree) -> None:
    a = _write(tree / 'presets' / 'a.milk')
    b = _write(tree / 'presets' / 'b.milk')
    (tree / 'excluded_presets.txt').write_text('presets/a.milk\npresets/b.milk\n', encoding='utf-8')
    e = _effect()

    assert e.quarantine_category(EXCLUDED) == 2
    assert e._load_excluded_presets() == set()

    assert e.undo_last_bulk_state_change() is not None
    assert a.is_file() and b.is_file()
    assert e._load_excluded_presets() == {'presets/a.milk', 'presets/b.milk'}

    assert e.redo_last_bulk_state_change() is not None
    assert not a.exists() and (tree / 'quarantine' / 'a.milk').is_file()
    assert e._load_excluded_presets() == set()


def test_undo_refuses_and_changes_nothing_when_the_old_path_is_taken(tree) -> None:
    e, _on, off = _disabled_setup(tree)
    e.quarantine_category(DISABLED)
    state_after = (set(e._disabled_presets), set(e._deleted_presets))
    _write(off[1])                            # something new landed at an old path

    result = e.undo_last_bulk_state_change()
    assert result is not None and result.startswith('refused')
    # Neither file moved (the first one could have; all-or-nothing).
    assert (tree / 'quarantine' / 'pack' / off[0].name).is_file()
    assert not off[0].exists()
    assert off[1].read_text(encoding='utf-8') == f'preset {off[1].name}'
    assert (set(e._disabled_presets), set(e._deleted_presets)) == state_after
    assert len(_states(tree, 'state')) == 1, 'the snapshot stays for a later retry'
    assert _states(tree, 'redo') == []


def test_undo_refuses_a_snapshot_that_points_outside_the_preset_folders(tree, tmp_path) -> None:
    e, _on, _off = _disabled_setup(tree)
    e.quarantine_category(DISABLED)
    outside = _write(tmp_path / 'elsewhere' / 'keep.milk')
    snap = _states(tree, 'state')[0]
    payload = json.loads(snap.read_text(encoding='utf-8'))
    payload['moves'].append({'from': str(tmp_path / 'elsewhere' / 'gone.milk'),
                             'to': str(outside), 'excluded': False})
    snap.write_text(json.dumps(payload), encoding='utf-8')

    assert e.undo_last_bulk_state_change().startswith('refused')
    assert outside.is_file() and not (tmp_path / 'elsewhere' / 'gone.milk').exists()
    assert not any((tree / 'presets' / 'pack').glob('off_*.milk'))


def test_empty_shift_q_writes_no_snapshot(tree) -> None:
    e = _effect()
    assert e.quarantine_category(DISABLED) == 0
    assert _states(tree, 'state') == []


def test_plain_state_undo_still_works(tree) -> None:
    """A snapshot with no moves (enable/disable) restores the sets only."""
    e = _effect()
    e._disabled_presets = {'x'}
    e._snapshot_bulk_state('disable-all')
    e._disabled_presets = {'x', 'y'}
    assert e.undo_last_bulk_state_change().startswith('disable-all')
    assert e._disabled_presets == {'x'}
    assert e.redo_last_bulk_state_change() is not None
    assert e._disabled_presets == {'x', 'y'}
