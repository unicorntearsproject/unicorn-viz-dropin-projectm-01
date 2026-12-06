"""Regressions for audit 2026-11-26 P2-23 and P2-25 (projectm-01).

- P2-23: a preset load compiles shaders synchronously on the render thread.
  The start preset was loaded inside ``_init()``, i.e. at the start of every
  scene transition into projectM, and the preset manager loaded a preset on
  every Up/Down key event.  Now the start preset waits for the transition to
  end and the manager preview loads only the selection it settles on.
- P2-25: the effects-browser thumbnail (core builds a second instance at
  480x270, ``unicornviz/app.py`` ``_eb_rebuild_thumb``) shared the module's
  native bridge, so its ``_init`` resized the on-air engine, loaded a random
  preset into it and replaced its callbacks, and every thumbnail frame
  pushed the thumbnail size, timing and PCM again.

The native library is never loaded: a fake bridge records every call, and
the GL helpers ``_init`` uses are stubbed, so no GL context is needed.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import projectm_effect as pm  # noqa: E402
from unicornviz.effects.base import AudioData  # noqa: E402

_PATHS = [Path(f'/presets/pack/p{i:02d}.milk') for i in range(12)]


class _FakeBridge:
    """Records what the effect asks of libprojectM."""

    def __init__(self, _library_hint: str = '') -> None:
        self.sizes: list[tuple[int, int]] = []
        self.loads: list[tuple[str, bool]] = []
        self.callbacks: list[object] = []
        self.timing_calls = 0
        self.pcm_calls = 0
        self.renders = 0

    def configure(self, width, height, *_rest) -> None:
        if not self.sizes or self.sizes[-1] != (width, height):
            self.sizes.append((width, height))

    def set_window_size(self, width: int, height: int) -> None:
        self.sizes.append((width, height))

    def install_event_callbacks(self, failed_cb, requested_cb) -> None:
        self.callbacks.append((failed_cb, requested_cb))

    def load_preset(self, path: str, smooth: bool) -> None:
        self.loads.append((path, smooth))

    def set_timing(self, *_args) -> None:
        self.timing_calls += 1

    def add_pcm(self, _waveform) -> None:
        self.pcm_calls += 1

    def render(self) -> None:
        self.renders += 1

    def prime(self, *_args) -> None:
        pass

    def destroy(self) -> None:
        pass


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def env(monkeypatch):
    """Hermetic ProjectMEffect construction: fake bridge, no GL, no disk."""
    created: list[_FakeBridge] = []

    def _make_bridge(hint: str = '') -> _FakeBridge:
        bridge = _FakeBridge(hint)
        created.append(bridge)
        return bridge

    monkeypatch.setattr(pm, '_ProjectMBridge', _make_bridge)
    monkeypatch.setattr(pm, '_shared_bridge', None)
    monkeypatch.setattr(pm, '_bridge_owner', None, raising=False)
    items = [
        pm._PresetCatalogItem(p, p.stem, 'pack', ('pack',), (), True) for p in _PATHS
    ]
    monkeypatch.setattr(pm, '_catalog_cache', items)
    monkeypatch.setattr(pm.ProjectMEffect, '_load_preset_state', lambda self: None)
    monkeypatch.setattr(pm.ProjectMEffect, '_make_program',
                        lambda self, *_a: mock.MagicMock())
    monkeypatch.setattr(pm.ProjectMEffect, '_fullscreen_quad',
                        lambda self, *_a, **_k: (mock.MagicMock(), mock.MagicMock()))
    clock = _Clock()
    monkeypatch.setattr(pm.ProjectMEffect, '_clock', clock, raising=False)
    return created, clock


_CONFIG = {'smooth_transition': True, 'solid_color_skip_enabled': False,
           'preset_duration': 20.0}


def _effect(width: int = 1920, height: int = 1080) -> pm.ProjectMEffect:
    return pm.ProjectMEffect(None, width, height, dict(_CONFIG))


def _frame(effect: pm.ProjectMEffect, dt: float = 1 / 60) -> None:
    effect.update(dt, AudioData())
    effect.render()


def _started() -> pm.ProjectMEffect:
    """An on-air instance one frame past its start preset.

    The extra frame matters: _load_current_preset() refuses a second load in
    the tick of the first, and key events arrive between frames.
    """
    effect = _effect()
    _frame(effect)
    _frame(effect)
    return effect


# ------------------------------------------------------------------ P2-23

def test_start_preset_waits_for_the_transition_to_end(env) -> None:
    created, _clock = env
    effect = _effect()
    bridge = created[0]
    assert bridge.loads == [], 'no preset compile inside _init (scene-change frame)'

    effect.transition_active = True
    for _ in range(30):
        _frame(effect)
    assert bridge.loads == [], 'no preset compile while the crossfade renders two effects'

    effect.transition_active = False
    _frame(effect)
    assert len(bridge.loads) == 1
    assert bridge.loads[0][0] == str(effect._preset_paths[effect._preset_index])
    _frame(effect)
    assert len(bridge.loads) == 1


def test_preset_chosen_mid_transition_is_not_overridden(env) -> None:
    created, _clock = env
    effect = _effect()
    effect.transition_active = True
    _frame(effect)
    effect.goto_preset(5)            # e.g. auto-vj-01 picking a preset at the switch
    effect.transition_active = False
    for _ in range(5):
        _frame(effect)
    assert [path for path, _ in created[0].loads] == [str(_PATHS[5])]


def test_held_manager_key_loads_only_the_settled_preset(env) -> None:
    created, clock = env
    effect = _started()
    bridge = created[0]
    bridge.loads.clear()
    effect.set_manager_preview_active(True)

    # Key repeat: one selection change every 30 ms through ten presets.
    for i in range(1, 11):
        label = effect.goto_preset_path(str(_PATHS[i]))
        assert label == _PATHS[i].stem
        assert effect.current_preset_path == str(_PATHS[i])
        clock.now += 0.03
        _frame(effect)
    assert bridge.loads == [], 'no compile per key-repeat event'

    clock.now += effect._PREVIEW_SETTLE_S
    _frame(effect)
    assert [path for path, _ in bridge.loads] == [str(_PATHS[10])]
    for _ in range(5):
        clock.now += 0.1
        _frame(effect)
    assert len(bridge.loads) == 1


def test_closing_the_manager_loads_a_pending_selection_at_once(env) -> None:
    created, _clock = env
    effect = _started()
    bridge = created[0]
    bridge.loads.clear()
    effect.set_manager_preview_active(True)
    effect.goto_preset_path(str(_PATHS[3]))
    effect.set_manager_preview_active(False)   # revert / close path in core
    assert [path for path, _ in bridge.loads] == [str(_PATHS[3])]


def test_goto_without_the_manager_still_loads_immediately(env) -> None:
    created, _clock = env
    effect = _started()
    created[0].loads.clear()
    effect.goto_preset_path(str(_PATHS[7]))
    assert [path for path, _ in created[0].loads] == [str(_PATHS[7])]


# ------------------------------------------------------------------ P2-25

def test_thumbnail_instance_leaves_the_on_air_engine_alone(env) -> None:
    created, _clock = env
    on_air = _effect()
    _frame(on_air)
    bridge = created[0]
    loads = list(bridge.loads)
    sizes = list(bridge.sizes)
    callbacks = list(bridge.callbacks)
    timing, pcm, renders = bridge.timing_calls, bridge.pcm_calls, bridge.renders

    thumb = _effect(480, 270)        # unicornviz/app.py _EB_THUMB_W x _EB_THUMB_H
    for _ in range(60):
        on_air.update(1 / 60, AudioData())
        on_air.render()
        _frame(thumb)

    assert len(created) == 1, 'the thumbnail must not build a second native engine'
    assert bridge.loads == loads, 'thumbnail loaded a preset into the on-air engine'
    assert bridge.sizes == sizes, 'thumbnail resized the on-air engine'
    assert bridge.callbacks == callbacks, 'thumbnail replaced the on-air callbacks'
    # Only the on-air instance drives the engine: one timing/PCM/render a frame.
    assert bridge.timing_calls - timing == 60
    assert bridge.pcm_calls - pcm == 60
    assert bridge.renders - renders == 60
    thumb.destroy()
    _frame(on_air)
    assert bridge.sizes == sizes


def test_thumbnail_takes_the_engine_once_projectm_leaves_the_air(env) -> None:
    created, _clock = env
    on_air = _effect()
    _frame(on_air)
    thumb = _effect(480, 270)
    _frame(thumb)
    on_air.destroy()                 # the show moved on to another effect
    _frame(thumb)
    bridge = created[0]
    assert bridge.sizes[-1] == (480, 270)
    assert thumb._bridge is bridge
    assert len(bridge.loads) == 2    # on-air start preset, then the thumbnail's


def test_same_size_successor_shares_the_engine(env) -> None:
    """projectM -> projectM scene changes (ProjectM-only mode) keep one engine."""
    created, _clock = env
    outgoing = _effect()
    _frame(outgoing)
    incoming = _effect()
    assert incoming._bridge is created[0]
    assert len(created) == 1
