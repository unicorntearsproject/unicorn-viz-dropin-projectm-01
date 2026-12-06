"""Audit 2026-11-26 P2-22 remainder: projectM renders into a private FBO.

projectM draws at (0, 0) of the window size it was given and ignores the
caller's viewport.  Rendered straight into the app's target, its picture was
clipped to a corner under ``render.internal_scale < 1`` and cropped (not
fitted) inside Candy Frame's inset viewport.  The effect now renders into a
private framebuffer at ``self.width`` x ``self.height`` and blits that into
the caller's framebuffer at the caller's viewport.

The native library is never loaded.  ``_PatternLib`` stands in for it and
behaves like projectM where it matters: it draws a four-colour quadrant
pattern at (0, 0, W, H) of its window size into whatever FBO it is handed,
honouring the scissor state it inherits.  Offscreen EGL only; skips when no
context can be created.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import projectm_effect as pm  # noqa: E402

W, H = 64, 32
# Bottom-left, bottom-right, top-left, top-right (GL rows go up).
_COLORS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))
_WHITE = (255, 255, 255)
_BAND = 8          # edge band is 1/8 of the picture wide


@pytest.fixture(scope='module')
def gl():
    moderngl = pytest.importorskip('moderngl')
    try:
        ctx = moderngl.create_standalone_context(require=330, backend='egl')
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f'no headless EGL context: {exc}')
    egl = ctypes.CDLL(ctypes.util.find_library('EGL') or 'libEGL.so.1')
    egl.eglGetProcAddress.restype = ctypes.c_void_p
    egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]

    def resolve(name: bytes) -> int:
        return egl.eglGetProcAddress(name) or 0

    yield ctx, resolve
    ctx.release()


class _PatternLib:
    """The libprojectM entry points the bridge calls, drawing a known pattern."""

    def __init__(self, resolve) -> None:
        def fn(name, restype, *argtypes):
            return ctypes.CFUNCTYPE(restype, *argtypes)(resolve(name))

        u, i = ctypes.c_uint, ctypes.c_int
        self._bind_fbo = fn(b'glBindFramebuffer', None, u, u)
        self._viewport = fn(b'glViewport', None, i, i, i, i)
        self._scissor = fn(b'glScissor', None, i, i, i, i)
        self._enable = fn(b'glEnable', None, u)
        self._is_enabled = fn(b'glIsEnabled', ctypes.c_ubyte, u)
        self._get = fn(b'glGetIntegerv', None, u, ctypes.POINTER(i))
        self._clear_color = fn(b'glClearColor', None, ctypes.c_float, ctypes.c_float,
                               ctypes.c_float, ctypes.c_float)
        self._clear = fn(b'glClear', None, u)
        self.size = (W, H)
        self.renders: list[int] = []

    def projectm_set_window_size(self, _handle, w, h) -> None:
        self.size = (int(w), int(h))

    def _draw(self, fbo: int) -> None:
        # Inherited scissor, as a real draw would respect it.
        box = (ctypes.c_int * 4)()
        self._get(0x0C10, box)
        scissor_on = bool(self._is_enabled(0x0C11))
        self._bind_fbo(0x8D40, fbo)
        w, h = self.size
        self._viewport(0, 0, w, h)
        self._enable(0x0C11)
        quads = ((0, 0), (w // 2, 0), (0, h // 2), (w // 2, h // 2))
        rects = [(qx, qy, w // 2, h // 2) for qx, qy in quads]
        # A white band around the edge shows whether the picture was fitted
        # (band visible at the viewport edge) or cropped (band cut away).
        bw, bh = w // _BAND, h // _BAND
        band = [(0, 0, w, bh), (0, h - bh, w, bh), (0, 0, bw, h), (w - bw, 0, bw, h)]
        fills = list(zip(rects, _COLORS)) + [(r, _WHITE) for r in band]
        for (rx, ry, rw, rh), rgb in fills:
            x0, y0, x1, y1 = rx, ry, rx + rw, ry + rh
            if scissor_on:
                x0, y0 = max(x0, box[0]), max(y0, box[1])
                x1, y1 = min(x1, box[0] + box[2]), min(y1, box[1] + box[3])
            if x1 <= x0 or y1 <= y0:
                continue
            self._scissor(x0, y0, x1 - x0, y1 - y0)
            self._clear_color(*(c / 255.0 for c in rgb), 1.0)
            self._clear(0x4000)

    def projectm_opengl_render_frame_fbo(self, _handle, fbo) -> None:
        self.renders.append(int(fbo.value))
        self._draw(int(fbo.value))

    def projectm_opengl_render_frame(self, _handle) -> None:  # pragma: no cover
        self._draw(0)


def _bridge(resolve, lib):
    bridge = pm._ProjectMBridge.__new__(pm._ProjectMBridge)
    bridge._lib = lib
    bridge._handle = 1
    bridge.gl_state = pm._GLStateGuard(resolve)
    bridge._gl_get_integerv = ctypes.CFUNCTYPE(
        None, ctypes.c_uint, ctypes.POINTER(ctypes.c_int))(resolve(b'glGetIntegerv'))
    bridge._configured = None
    return bridge


def _effect(ctx, bridge):
    effect = pm.ProjectMEffect.__new__(pm.ProjectMEffect)
    effect.ctx = ctx
    effect.width, effect.height = W, H
    effect.config = {'solid_color_skip_enabled': False}
    effect._bridge = bridge
    effect._preview_load_due = None
    effect._prime_pending = 0
    effect.time = 0.0
    effect._manager_preview_active = False
    effect._preset_paths = []
    return effect


def _render(gl, target_size, viewport, *, direct=False):
    """Render one frame the way core does; return the target's RGB pixels."""
    ctx, resolve = gl
    lib = _PatternLib(resolve)
    bridge = _bridge(resolve, lib)
    if direct:
        # The pre-fix path, as for a library with no private-target support.
        bridge.__class__ = type('_DirectBridge', (pm._ProjectMBridge,),
                                {'supports_offscreen': False})
    effect = _effect(ctx, bridge)
    tex = ctx.texture(target_size, 4)
    target = ctx.framebuffer([tex])
    target.use()
    target.clear(0.5, 0.5, 0.5, 1.0)
    ctx.viewport = viewport
    full = viewport == (0, 0, *target_size)
    if not full:
        ctx.scissor = viewport              # what core does for an inset viewport
    try:
        effect.render()
    finally:
        ctx.scissor = None
    assert ctx.error == 'GL_NO_ERROR'
    # The app's binding and viewport are what it left.
    assert ctx.fbo.glo == target.glo and ctx.viewport == viewport
    px = np.frombuffer(target.read(components=3), dtype=np.uint8)
    px = px.reshape(target_size[1], target_size[0], 3).copy()
    target.release()
    tex.release()
    getattr(effect, '_release_private_target', lambda: None)()
    return px


def _assert_pattern_in(px, viewport) -> None:
    """The four quadrants sit at the centre of each quarter of ``viewport``,
    the edge band lines the viewport's edges and everything outside it is
    the untouched clear colour."""
    x, y, w, h = viewport
    for (fx, fy), rgb in zip(((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)), _COLORS):
        sample = px[y + int(h * fy), x + int(w * fx)]
        assert tuple(int(c) for c in sample) == rgb, (fx, fy, sample)
    # The edge band is visible just inside all four corners: fitted, not cropped.
    for cx, cy in ((x + 1, y + 1), (x + w - 2, y + 1), (x + 1, y + h - 2), (x + w - 2, y + h - 2)):
        assert tuple(int(c) for c in px[cy, cx]) == _WHITE, ('edge band', cx, cy, px[cy, cx])
    outside = np.ones(px.shape[:2], dtype=bool)
    outside[y:y + h, x:x + w] = False
    assert (np.abs(px[outside].astype(int) - 128) <= 1).all(), 'drew outside the viewport'


def test_scale_one_full_window_is_pixel_identical_to_the_direct_path(gl) -> None:
    private = _render(gl, (W, H), (0, 0, W, H))
    direct = _render(gl, (W, H), (0, 0, W, H), direct=True)
    assert np.array_equal(private, direct)
    _assert_pattern_in(private, (0, 0, W, H))


def test_reduced_internal_scale_fills_the_smaller_target(gl) -> None:
    # render.internal_scale 0.5: the target is half size, the effect is not.
    _assert_pattern_in(_render(gl, (W // 2, H // 2), (0, 0, W // 2, H // 2)), (0, 0, W // 2, H // 2))


def test_candy_frame_inset_viewport_gets_the_whole_picture(gl) -> None:
    viewport = (8, 4, 48, 24)
    _assert_pattern_in(_render(gl, (W, H), viewport), viewport)


def test_inset_viewport_at_reduced_scale(gl) -> None:
    viewport = (4, 2, 24, 12)
    _assert_pattern_in(_render(gl, (W // 2, H // 2), viewport), viewport)


def test_private_target_is_reused_and_rebuilt_on_resize(gl) -> None:
    ctx, resolve = gl
    effect = _effect(ctx, _bridge(resolve, _PatternLib(resolve)))
    first = effect._private_target()
    assert effect._private_target() is first
    effect.width, effect.height = W * 2, H * 2
    second = effect._private_target()
    assert second is not first and effect._pm_target[1].size == (W * 2, H * 2)
    effect._release_private_target()
    assert effect._pm_target is None


def test_prime_frames_go_to_the_private_target(gl) -> None:
    ctx, resolve = gl
    lib = _PatternLib(resolve)
    lib.projectm_set_frame_time = lambda *_a: None
    effect = _effect(ctx, _bridge(resolve, lib))
    effect._prime_pending = 3
    tex = ctx.texture((W, H), 4)
    target = ctx.framebuffer([tex])
    target.use()
    ctx.viewport = (0, 0, W, H)
    effect.render()
    private = effect._pm_target[0].glo
    assert lib.renders == [private] * 4
    effect._release_private_target()
    target.release()
    tex.release()
