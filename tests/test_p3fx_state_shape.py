"""A wrong-shape preset state file is reported, not ignored silently.

Audit 2026-11-26 P3-43: ``disabled_presets`` / ``deleted_presets`` that were
not lists were dropped without a word and the next save overwrote the file.
The loading behavior is unchanged (the field is still ignored); the load now
logs a warning naming the file.  Hermetic: state paths under tmp_path, no
native library, no GL.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import projectm_effect as pm  # noqa: E402


def _effect(monkeypatch, tmp_path: Path, payload: dict) -> 'pm.ProjectMEffect':
    state = tmp_path / 'runtime' / 'preset_manager_state.json'
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps(payload), encoding='utf-8')
    monkeypatch.setattr(pm.ProjectMEffect, '_runtime_preset_state_file',
                        lambda self: state)
    monkeypatch.setattr(pm.ProjectMEffect, '_legacy_preset_state_file',
                        lambda self: tmp_path / 'legacy.json')
    e = pm.ProjectMEffect.__new__(pm.ProjectMEffect)
    e._disabled_presets = set()
    e._deleted_presets = set()
    return e


def test_non_list_fields_warn_and_are_ignored(monkeypatch, tmp_path, caplog) -> None:
    e = _effect(monkeypatch, tmp_path,
                {'disabled_presets': 'a.milk', 'deleted_presets': {'b': 1}})
    with caplog.at_level(logging.WARNING, logger=pm.log.name):
        e._load_preset_state()
    assert e._disabled_presets == set()
    assert e._deleted_presets == set()
    text = caplog.text
    assert 'disabled_presets is not a list' in text
    assert 'deleted_presets is not a list' in text


def test_list_fields_load_without_warning(monkeypatch, tmp_path, caplog) -> None:
    e = _effect(monkeypatch, tmp_path,
                {'disabled_presets': ['a.milk', ' '], 'deleted_presets': ['b.milk']})
    with caplog.at_level(logging.WARNING, logger=pm.log.name):
        e._load_preset_state()
    assert e._disabled_presets == {'a.milk'}
    assert e._deleted_presets == {'b.milk'}
    assert 'not a list' not in caplog.text
