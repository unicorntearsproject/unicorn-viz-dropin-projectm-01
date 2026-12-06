"""projectM preset host drop-in for Unicorn Viz.

Phase 1 embeds libprojectM as a single Unicorn Viz effect using the C API via
`ctypes`. When the native library or presets are unavailable, the effect falls
back to an internal shader so the playlist remains stable.

Diagnostics
-----------
Three libprojectM-4 callbacks are wired to Python's logging system:

* **Global log callback** (``projectm_set_log_callback``): routes libprojectM's
  own internal messages (shader compilation errors, I/O errors, etc.) into this
  module's logger.  WARN and above are always forwarded; DEBUG/TRACE are
  forwarded only when the Python log level is DEBUG.

* **Preset-switch-failed callback**: fires with the failing preset filename and
  the error message every time libprojectM rejects a preset (bad GLSL, corrupt
  file).  These are logged at WARNING and also accumulated in
  ``ProjectMEffect.failed_presets`` for inspection.

* **Preset-switch-requested callback**: fires when libprojectM decides to
  auto-advance.  Logged at DEBUG so normal operation stays quiet.

Solid-color preset detection
-----------------------------
This is a VJ backdrop, not a MilkDrop viewer — a preset that sits on one
flat color for any real stretch of time reads as a dead stream, whether
that color is black, white, or a saturated wall of red.  So every
rendered frame while a preset is active, five 48×48 blocks spread across
the framebuffer (see ``_COLOR_SAMPLE_POINTS``) are sampled via
``glReadPixels`` and pooled into one combined set of pixel values.  If
their standard deviation is below ``solid_color_std_threshold`` (default
4.0, out of 255), that frame counts as "functionally one color" —
sampling all five spread-out blocks together, not just one, means a
frame that's genuinely half one color and half another still reads as
high-variance and is correctly not flagged, even though each block might
look locally flat on its own.

``solid_color_duration`` (default 0.2 s) is how long the screen has to
stay *continuously* solid-color before the preset is excluded — a single
solid-color frame doesn't count, but 0.2 s of them in a row does.  The
running streak resets to zero the instant a frame reads as not-flat, so
a preset that goes solid black, recovers, then goes solid blue two
seconds later still gets caught — the two spans don't need to match or
connect, either one independently crossing the duration threshold is
enough.  There is deliberately no warm-up grace period before tracking
starts: a preset that opens on a flat color and takes its time waking up
reads exactly as bad on a live stream as one that's permanently flat, so
both trigger identically (raise ``preset_warmup_frames`` instead if a
specific slow-building preset is worth keeping).  Off by default (opt-in,
2026-09-12: the library is already clean of flat presets) -- set
``solid_color_skip_enabled = true`` in ``[effects.ProjectMEffect]`` to
turn the mechanism back on.

Excluded presets are recorded permanently in ``excluded_presets.txt`` as
paths **relative to this drop-in directory**, so the list keeps working
from any checkout; legacy absolute entries are rebased and de-duplicated
automatically on first read.

Preset warm-up priming
----------------------
``preset_warmup_frames`` (default 0, off) renders that many throwaway frames
immediately after a preset loads, before the first visible frame.  A preset's
"warm-up" is its feedback texture filling in over successive rendered frames,
not a time ramp — so claiming a later frame time does nothing for it, and only
actually running frames arrives pre-warmed.  Costs those frames once per preset
change; raise it if slow-building presets are being excluded that you want to
keep.
"""
from __future__ import annotations

__version__ = '0.12.15'

import ctypes
import ctypes.util
import logging
import os
import random
import json
import re
import shutil
import tempfile
import threading
import time
import weakref
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path

import moderngl
import numpy as np
import sdl2

from unicornviz.effects.base import AudioData, BaseEffect
from unicornviz.paths import APP_ROOT, resolve_path

try:  # core beta.209+: per-user fallback for a read-only install (A-P2-13)
    from unicornviz.paths import resolve_writable_path as _resolve_writable_path
except ImportError:  # older core: state stays under APP_ROOT as before
    _resolve_writable_path = None

log = logging.getLogger(__name__)

_STATE_REL = Path('runtime') / 'projectm' / 'preset_manager_state.json'


def _writable_state_file() -> Path:
    """The manager state file: under APP_ROOT unless that is read-only.

    Byte-for-byte today's path whenever it can be written; otherwise core's
    per-user fallback (nothing created, moved or migrated).  An older core
    without the helper keeps today's path.
    """
    preferred = APP_ROOT / _STATE_REL
    if _resolve_writable_path is None:
        return preferred
    chosen = _resolve_writable_path(_STATE_REL)
    return preferred if chosen == resolve_path(_STATE_REL) else chosen

# libprojectM log-level constants (projectm_log_level enum from logging.h)
_PM_LOG_TRACE = 1
_PM_LOG_DEBUG = 2
_PM_LOG_INFO  = 3
_PM_LOG_WARN  = 4
_PM_LOG_ERROR = 5
_PM_LOG_FATAL = 6

# Map libprojectM levels to Python logging levels
_PM_TO_PY_LEVEL: dict[int, int] = {
    _PM_LOG_TRACE: logging.DEBUG,
    _PM_LOG_DEBUG: logging.DEBUG,
    _PM_LOG_INFO:  logging.INFO,
    _PM_LOG_WARN:  logging.WARNING,
    _PM_LOG_ERROR: logging.ERROR,
    _PM_LOG_FATAL: logging.CRITICAL,
}

_GL_DRAW_FRAMEBUFFER_BINDING = 0x8CA6
_GL_RGB = 0x1907
_GL_UNSIGNED_BYTE = 0x1401
_PROJECTM_MONO = 1

# GL state _GLStateGuard saves around libprojectM's render (values from
# glcorearb.h, OpenGL 3.3 core).
_GL_GUARDED_CAPS = (0x0BE2, 0x0B71, 0x0B44, 0x0C11)  # BLEND, DEPTH_TEST, CULL_FACE, SCISSOR_TEST
_GL_BLEND_FACTORS = (0x80C9, 0x80C8, 0x80CB, 0x80CA)  # SRC_RGB, DST_RGB, SRC_ALPHA, DST_ALPHA
_GL_BLEND_EQUATIONS = (0x8009, 0x883D)                 # EQUATION_RGB, EQUATION_ALPHA
_GL_READ_FRAMEBUFFER_BINDING = 0x8CAA
_GL_DRAW_FRAMEBUFFER = 0x8CA9
_GL_READ_FRAMEBUFFER = 0x8CA8
_GL_VIEWPORT = 0x0BA2
_GL_SCISSOR_BOX = 0x0C10
_GL_CURRENT_PROGRAM = 0x8B8D
_GL_VERTEX_ARRAY_BINDING = 0x85B5
_GL_ACTIVE_TEXTURE = 0x84E0
_GL_TEXTURE0 = 0x84C0
_GL_TEXTURE_2D = 0x0DE1
_GL_TEXTURE_BINDING_2D = 0x8069
_GL_SAMPLER_BINDING = 0x8919
# Texture units whose 2-D texture and sampler bindings are restored.
_GL_GUARDED_UNITS = 8
_GL_SCISSOR_TEST = 0x0C11
_GL_COLOR_BUFFER_BIT = 0x4000
_GL_NEAREST = 0x2600
_GL_LINEAR = 0x2601

# Lazy-loaded glReadPixels symbol used by the solid-color-preset detector.
_gl_read_pixels: ctypes._CFuncPtr | None = None


@dataclass(slots=True)
class _PresetCatalogItem:
    """Catalog entry describing one discovered projectM preset file."""

    path: Path
    display_name: str
    pack_name: str
    category_path: tuple[str, ...]
    tags: tuple[str, ...]
    enabled: bool


def _get_glReadPixels() -> ctypes._CFuncPtr | None:
    """Return a ctypes wrapper for glReadPixels, loading libGL on first call."""
    global _gl_read_pixels
    if _gl_read_pixels is not None:
        return _gl_read_pixels
    for lib_name in ('libGL.so.1', 'libGL.so', 'opengl32.dll', 'libGL.dylib'):
        try:
            lib = ctypes.CDLL(lib_name)
            fn = lib.glReadPixels
            fn.restype = None
            fn.argtypes = [
                ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int,
                ctypes.c_uint, ctypes.c_uint,
                ctypes.c_void_p,
            ]
            _gl_read_pixels = fn
            return fn
        except (OSError, AttributeError):
            continue
    return None

# ctypes callback types (kept alive as module-level to prevent GC)
_LogCbType = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p)
_SwitchFailedCbType = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p)
_SwitchRequestedCbType = ctypes.CFUNCTYPE(None, ctypes.c_bool, ctypes.c_void_p)

# Module-level log callback (global, not per-instance); stored here so the
# ctypes wrapper is never garbage-collected while the library is loaded.
_global_log_cb: _LogCbType | None = None

# Keep one bridge alive for the app lifetime so returning to ProjectM presets
# does not need to recreate the native projectM engine each time.
_shared_bridge: _ProjectMBridge | None = None

# The instance whose picture the shared bridge is drawing (audit 2026-11-26
# P2-25).  The effects browser builds a second, thumbnail-size instance while
# the on-air one is still running; sharing the native engine let that
# thumbnail resize it, load a random preset into it and take over its
# callbacks.  A weak reference, so an instance core never destroyed cannot
# hold the bridge forever.
_bridge_owner: weakref.ReferenceType[ProjectMEffect] | None = None


def _live_bridge_owner() -> ProjectMEffect | None:
    """Return the instance that currently drives the shared bridge, if any."""
    return _bridge_owner() if _bridge_owner is not None else None

# Module-level filesystem-scan cache: the raw preset walk, independent of
# which presets are currently enabled/disabled/trashed.  Cleared only by
# rescan_preset_files(); see _scan_preset_files() for why.
_file_scan_cache: list[tuple[Path, Path, str]] | None = None

# Guards the one-time catalog build, so prescan_catalog_async() (background,
# during the splash) and warm_up() (main thread, after it) never both scan, and
# the background catalog rebuild hand-off.  Module level because the caches it
# protects are module level too, and because it must exist even for instances
# built without running _init() (the manager tests do exactly that).
_catalog_lock = threading.Lock()

# Module-level catalog cache: populated by warm_up() or on first _build_preset_catalog()
# call, reused by every subsequent _init() so the 10k-file disk scan only happens once.
# Invalidated and refreshed by refresh_preset_catalog() on any state change.
_catalog_cache: list | None = None  # list[_PresetCatalogItem]
# Marker used to rebase legacy absolute entries in excluded_presets.txt.
_EXCLUSION_PATH_MARKER = '/drop-ins/projectm-01/'
# Seconds a preset may stay continuously on one flat color before it is
# auto-excluded. Deliberately short: this is a VJ backdrop, not a
# MilkDrop viewer, and a multi-second stretch of solid color reads as a
# dead screen.
_SOLID_COLOR_DURATION_DEFAULT = 0.2
# Standard deviation (0-255 scale) of the pooled sampled pixels below
# which a frame counts as "functionally one color".
_SOLID_COLOR_STD_THRESHOLD_DEFAULT = 4.0

_VERT = """
#version 330
in vec2 in_vert;
out vec2 v_uv;
void main() {
    v_uv = in_vert * 0.5 + 0.5;
    gl_Position = vec4(in_vert, 0.0, 1.0);
}
"""

_FRAG_FALLBACK = """
#version 330
uniform float iTime;
uniform float iBass;
uniform float iMid;
uniform float iTreble;
in vec2 v_uv;
out vec4 fragColor;

vec3 palette(float t) {
    vec3 a = vec3(0.55, 0.45, 0.60);
    vec3 b = vec3(0.45, 0.50, 0.40);
    vec3 c = vec3(1.00, 1.00, 1.00);
    vec3 d = vec3(0.18, 0.12, 0.62);
    return a + b * cos(6.28318 * (c * t + d));
}

void main() {
    vec2 uv = v_uv * 2.0 - 1.0;
    float r = length(uv);
    float ang = atan(uv.y, uv.x);
    float swirl = sin(ang * 5.0 - iTime * (0.8 + iMid * 1.2) + r * 9.0);
    float pulse = 0.35 + iBass * 0.8;
    float ring = smoothstep(0.78 + pulse * 0.10, 0.10, abs(r - 0.45 - 0.08 * swirl));
    float haze = exp(-3.2 * r) * (0.4 + iTreble * 0.8);
    vec3 col = palette(r * 0.8 + iTime * 0.08 + swirl * 0.1);
    col *= 0.35 + ring + haze;
    fragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
}
"""


def _sdl_gl_resolve(name: bytes) -> int:
    """Address of a GL entry point in the current SDL GL context (0 if absent)."""
    return ctypes.cast(sdl2.SDL_GL_GetProcAddress(name), ctypes.c_void_p).value or 0


class _GLStateGuard:
    """Save and restore the GL state libprojectM changes inside its render.

    moderngl caches what it last set -- bound framebuffer, viewport, enables,
    blend, program -- and never re-reads GL, so whatever the native renderer
    left behind (its own FBO or viewport, blending on, its program, VAO,
    textures and samplers) leaked into the next pass drawn after it (audit
    2026-11-26 P2-22).  ``save()`` reads the real state before the call and
    ``restore()`` puts it back, which keeps moderngl's cache true.

    ``resolve(name) -> address`` looks up GL entry points in the current
    context: SDL's resolver in the app, any other one (EGL) in tests.  A
    save plus restore is about 85 GL calls (tens of microseconds) per
    guarded native call; render thread only.
    """

    def __init__(self, resolve) -> None:
        def gl(name: bytes, restype, *argtypes):
            address = resolve(name)
            if not address:
                raise RuntimeError(f'{name.decode()} not available in the active GL context')
            return ctypes.CFUNCTYPE(restype, *argtypes)(address)

        u, i = ctypes.c_uint, ctypes.c_int
        self._get = gl(b'glGetIntegerv', None, u, ctypes.POINTER(i))
        self._is_enabled = gl(b'glIsEnabled', ctypes.c_ubyte, u)
        self._enable = gl(b'glEnable', None, u)
        self._disable = gl(b'glDisable', None, u)
        self._bind_framebuffer = gl(b'glBindFramebuffer', None, u, u)
        self._viewport = gl(b'glViewport', None, i, i, i, i)
        self._scissor = gl(b'glScissor', None, i, i, i, i)
        self._blend_func = gl(b'glBlendFuncSeparate', None, u, u, u, u)
        self._blend_equation = gl(b'glBlendEquationSeparate', None, u, u)
        self._use_program = gl(b'glUseProgram', None, u)
        self._bind_vertex_array = gl(b'glBindVertexArray', None, u)
        self._active_texture = gl(b'glActiveTexture', None, u)
        self._bind_texture = gl(b'glBindTexture', None, u, u)
        self._bind_sampler = gl(b'glBindSampler', None, u, u)
        self._blit = gl(b'glBlitFramebuffer', None, i, i, i, i, i, i, i, i, u, u)
        self._one = i(0)
        self._four = (i * 4)()

    def _int(self, pname: int) -> int:
        self._get(pname, ctypes.byref(self._one))
        return int(self._one.value)

    def _int4(self, pname: int) -> tuple[int, int, int, int]:
        self._get(pname, self._four)
        return tuple(self._four)  # type: ignore[return-value]

    def save(self) -> tuple:
        """Read the state ``restore()`` puts back."""
        active = self._int(_GL_ACTIVE_TEXTURE)
        units = []
        for unit in range(_GL_GUARDED_UNITS):
            self._active_texture(_GL_TEXTURE0 + unit)
            units.append((self._int(_GL_TEXTURE_BINDING_2D), self._int(_GL_SAMPLER_BINDING)))
        self._active_texture(active)
        return (
            self._int(_GL_DRAW_FRAMEBUFFER_BINDING),
            self._int(_GL_READ_FRAMEBUFFER_BINDING),
            self._int4(_GL_VIEWPORT),
            self._int4(_GL_SCISSOR_BOX),
            tuple(bool(self._is_enabled(cap)) for cap in _GL_GUARDED_CAPS),
            tuple(self._int(p) for p in _GL_BLEND_FACTORS),
            tuple(self._int(p) for p in _GL_BLEND_EQUATIONS),
            self._int(_GL_CURRENT_PROGRAM),
            self._int(_GL_VERTEX_ARRAY_BINDING),
            active,
            tuple(units),
        )

    def restore(self, state: tuple) -> None:
        """Put back the state ``save()`` returned."""
        (draw, read, viewport, scissor, caps, factors, equations,
         program, vertex_array, active, units) = state
        self._bind_framebuffer(_GL_DRAW_FRAMEBUFFER, draw)
        self._bind_framebuffer(_GL_READ_FRAMEBUFFER, read)
        self._viewport(*viewport)
        self._scissor(*scissor)
        for cap, on in zip(_GL_GUARDED_CAPS, caps):
            (self._enable if on else self._disable)(cap)
        self._blend_func(*factors)
        self._blend_equation(*equations)
        self._use_program(program)
        self._bind_vertex_array(vertex_array)
        for unit, (texture, sampler) in enumerate(units):
            self._active_texture(_GL_TEXTURE0 + unit)
            self._bind_texture(_GL_TEXTURE_2D, texture)
            self._bind_sampler(unit, sampler)
        self._active_texture(active)

    def disable_scissor(self) -> None:
        """Turn the scissor test off (``restore()`` turns it back on)."""
        self._disable(_GL_SCISSOR_TEST)

    def blit_into_viewport(self, src_fbo: int, width: int, height: int) -> None:
        """Copy ``src_fbo``'s (0, 0, width, height) into the current viewport
        of the bound draw framebuffer, scaling when the sizes differ.

        Lives here because the guard already resolves the entry points.  The
        read binding is put back; the caller's scissor still applies.
        """
        read = self._int(_GL_READ_FRAMEBUFFER_BINDING)
        x, y, w, h = self._int4(_GL_VIEWPORT)
        self._bind_framebuffer(_GL_READ_FRAMEBUFFER, src_fbo)
        flt = _GL_NEAREST if (w, h) == (width, height) else _GL_LINEAR
        self._blit(0, 0, width, height, x, y, x + w, y + h, _GL_COLOR_BUFFER_BIT, flt)
        self._bind_framebuffer(_GL_READ_FRAMEBUFFER, read)


class _ProjectMBridge:
    """Thin ctypes bridge for the subset of libprojectM used in Phase 1."""

    def __init__(self, library_hint: str = '') -> None:
        self._lib = self._load_library(library_hint)
        self._bind_symbols()
        self._install_log_callback()
        self._load_proc_cb = self._make_load_proc()
        self._handle = self._lib.projectm_create_with_opengl_load_proc(self._load_proc_cb, None)
        if not self._handle:
            raise RuntimeError('projectM instance creation failed')
        self._gl_get_integerv = self._make_gl_get_integerv()
        # Wraps every native call that can touch GL; see _gl_call().
        self.gl_state = _GLStateGuard(_sdl_gl_resolve)
        # Per-instance callbacks (stored so ctypes wrappers survive GC)
        self._switch_failed_cb: _SwitchFailedCbType | None = None
        self._switch_requested_cb: _SwitchRequestedCbType | None = None
        # Last-applied configure() values, keyed the same as its own
        # parameters -- see configure()'s docstring.
        self._configured: tuple | None = None

    @property
    def handle(self):
        return self._handle

    def _gl_call(self, fn, *args) -> None:
        """Run a native call that can touch GL state, then restore that state.

        Rendering, loading a preset (shader compile, texture uploads) and a
        window resize (FBO reallocation) all bind GL objects inside
        libprojectM; see _GLStateGuard.
        """
        saved = self.gl_state.save()
        try:
            fn(*args)
        finally:
            self.gl_state.restore(saved)

    def destroy(self) -> None:
        if self._handle:
            self._lib.projectm_destroy(self._handle)
            self._handle = None

    def configure(
        self,
        width: int,
        height: int,
        fps_hint: int,
        beat_sensitivity: float,
        preset_duration: float,
        lock_preset: bool,
        start_clean: bool,
        texture_dirs: list[str],
    ) -> None:
        """Push runtime settings to libprojectM -- but only the ones that
        actually changed since the last call.

        ``update()`` calls this every frame (2026-09-12 perf finding: ~165ms/
        frame here, mostly ``projectm_set_texture_search_paths`` -- static
        config re-applied to the C API on every single frame is pure waste).
        Each setter below is now independently diffed against the last
        applied value and skipped when unchanged, so a steady-state frame
        (nothing but ``fps_hint`` moving, since that's derived from live
        ``dt``) does one cheap ctypes call instead of seven, and the
        expensive texture-search-path rebuild -- static for the process's
        whole life -- runs exactly once.
        """
        texture_key = tuple(texture_dirs)
        current = (
            int(width), int(height), int(fps_hint), float(beat_sensitivity),
            float(preset_duration), bool(lock_preset), bool(start_clean), texture_key,
        )
        prev = self._configured
        if prev == current:
            return
        if prev is None or (prev[0], prev[1]) != (current[0], current[1]):
            self._gl_call(self._lib.projectm_set_window_size,
                          self._handle, current[0], current[1])
        if prev is None or prev[2] != current[2]:
            self._lib.projectm_set_fps(self._handle, current[2])
        if prev is None or prev[3] != current[3]:
            self._lib.projectm_set_beat_sensitivity(self._handle, current[3])
        if prev is None or prev[4] != current[4]:
            self._lib.projectm_set_preset_duration(self._handle, current[4])
        if prev is None or prev[5] != current[5]:
            self._lib.projectm_set_preset_locked(self._handle, current[5])
        if prev is None or prev[6] != current[6]:
            self._lib.projectm_set_preset_start_clean(self._handle, current[6])
        if texture_key and (prev is None or prev[7] != current[7]):
            arr = (ctypes.c_char_p * len(texture_key))(
                *[path.encode('utf-8') for path in texture_key]
            )
            self._lib.projectm_set_texture_search_paths(self._handle, arr, len(texture_key))
        self._configured = current

    def set_window_size(self, width: int, height: int) -> None:
        self._gl_call(self._lib.projectm_set_window_size, self._handle, width, height)

    def set_timing(self, frame_time_seconds: float, fps_hint: int) -> None:
        self._lib.projectm_set_frame_time(self._handle, float(frame_time_seconds))
        self._lib.projectm_set_fps(self._handle, int(fps_hint))

    def load_preset(self, preset_path: str, smooth_transition: bool) -> None:
        # os.fsencode, not .encode('utf-8'): a file name that is not valid
        # UTF-8 reaches Python with surrogate escapes, and encoding it as
        # UTF-8 raised out of update() until core quarantined the effect
        # (audit 2026-11-26 P2-24).  fsencode gives back the original bytes.
        self._gl_call(
            self._lib.projectm_load_preset_file,
            self._handle,
            os.fsencode(preset_path),
            bool(smooth_transition),
        )

    def add_pcm(self, waveform: np.ndarray) -> None:
        samples = np.asarray(waveform, dtype=np.float32).reshape(-1)
        max_samples = int(self._lib.projectm_pcm_get_max_samples())
        if max_samples > 0 and samples.size > max_samples:
            samples = samples[-max_samples:]
        ptr = samples.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        self._lib.projectm_pcm_add_float(self._handle, ptr, int(samples.size), _PROJECTM_MONO)

    def render(self) -> None:
        fbo = self._current_draw_fbo()
        if fbo != 0 and hasattr(self._lib, 'projectm_opengl_render_frame_fbo'):
            self._gl_call(self._lib.projectm_opengl_render_frame_fbo,
                          self._handle, ctypes.c_uint32(fbo))
        else:
            self._gl_call(self._lib.projectm_opengl_render_frame, self._handle)

    @property
    def supports_offscreen(self) -> bool:
        """True when the library exports ``projectm_opengl_render_frame_fbo``."""
        return hasattr(self._lib, 'projectm_opengl_render_frame_fbo')

    def _render_into(self, fbo: int) -> None:
        """Render one frame into ``fbo`` with the caller's scissor off."""
        def draw() -> None:
            self.gl_state.disable_scissor()
            self._lib.projectm_opengl_render_frame_fbo(self._handle, ctypes.c_uint32(fbo))
        self._gl_call(draw)

    def render_offscreen(self, fbo: int, width: int, height: int) -> None:
        """Render into the private ``fbo`` (``width`` x ``height``, the size
        projectM was given), then blit it into the caller's viewport.

        projectM draws at (0, 0) of its own window size and ignores the
        viewport, so rendering straight into the caller's target clipped or
        misplaced it under ``render.internal_scale < 1`` and inside Candy
        Frame's inset viewport (audit 2026-11-26 P2-22).
        """
        self._render_into(fbo)
        self.gl_state.blit_into_viewport(fbo, width, height)

    def prime(self, frames: int, base_time: float, step: float,
              fbo: int | None = None) -> None:
        """Render throwaway frames to warm a freshly-loaded preset.

        A MilkDrop preset's "warm-up" is its feedback texture filling in over
        successive rendered frames — it is not a time ramp, so telling projectM
        a later frame time does nothing for it (this effect already reports a
        large randomized time via ``set_timing``).  The only way to arrive
        pre-warmed is to actually run frames, which is what this does.

        Every frame lands in the currently bound draw FBO and is immediately
        overdrawn by the caller's real render in the same tick, so nothing
        intermediate reaches the screen.  With ``fbo`` the frames go to that
        private framebuffer instead (see ``render_offscreen``).
        """
        for i in range(max(0, int(frames))):
            self._lib.projectm_set_frame_time(self._handle, float(base_time + step * (i + 1)))
            if fbo is None:
                self.render()
            else:
                self._render_into(fbo)

    def _current_draw_fbo(self) -> int:
        value = ctypes.c_int(0)
        self._gl_get_integerv(_GL_DRAW_FRAMEBUFFER_BINDING, ctypes.byref(value))
        return int(value.value)

    def install_event_callbacks(
        self,
        on_switch_failed: _SwitchFailedCbType,
        on_switch_requested: _SwitchRequestedCbType,
    ) -> None:
        """Register per-instance preset event callbacks."""
        self._switch_failed_cb = on_switch_failed
        self._switch_requested_cb = on_switch_requested
        if hasattr(self._lib, 'projectm_set_preset_switch_failed_event_callback'):
            self._lib.projectm_set_preset_switch_failed_event_callback(
                self._handle, self._switch_failed_cb, None
            )
        if hasattr(self._lib, 'projectm_set_preset_switch_requested_event_callback'):
            self._lib.projectm_set_preset_switch_requested_event_callback(
                self._handle, self._switch_requested_cb, None
            )

    @staticmethod
    def _load_library(library_hint: str) -> ctypes.CDLL:
        candidates: list[str] = []
        if library_hint:
            candidates.append(library_hint)
        for name in ('projectM-4', 'projectM'):
            found = ctypes.util.find_library(name)
            if found:
                candidates.append(found)
        candidates.extend([
            'libprojectM-4.so',
            'libprojectM.so',
            'libprojectM-4.dylib',
            'projectM-4.dll',
            'libprojectM-4.dll',
        ])
        errors: list[str] = []
        for candidate in candidates:
            try:
                return ctypes.CDLL(candidate)
            except OSError as exc:
                errors.append(f'{candidate}: {exc}')
        raise RuntimeError('libprojectM not found. Tried: ' + '; '.join(candidates or ['<none>']))

    def _bind_symbols(self) -> None:
        load_proc = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)
        self._lib.projectm_create_with_opengl_load_proc.argtypes = [load_proc, ctypes.c_void_p]
        self._lib.projectm_create_with_opengl_load_proc.restype = ctypes.c_void_p
        self._lib.projectm_destroy.argtypes = [ctypes.c_void_p]
        self._lib.projectm_destroy.restype = None
        self._lib.projectm_set_window_size.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
        self._lib.projectm_set_window_size.restype = None
        self._lib.projectm_set_fps.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        self._lib.projectm_set_fps.restype = None
        self._lib.projectm_set_frame_time.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self._lib.projectm_set_frame_time.restype = None
        self._lib.projectm_set_beat_sensitivity.argtypes = [ctypes.c_void_p, ctypes.c_float]
        self._lib.projectm_set_beat_sensitivity.restype = None
        self._lib.projectm_set_preset_duration.argtypes = [ctypes.c_void_p, ctypes.c_double]
        self._lib.projectm_set_preset_duration.restype = None
        self._lib.projectm_set_preset_locked.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        self._lib.projectm_set_preset_locked.restype = None
        self._lib.projectm_set_preset_start_clean.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        self._lib.projectm_set_preset_start_clean.restype = None
        self._lib.projectm_load_preset_file.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_bool]
        self._lib.projectm_load_preset_file.restype = None
        self._lib.projectm_pcm_get_max_samples.argtypes = []
        self._lib.projectm_pcm_get_max_samples.restype = ctypes.c_uint
        self._lib.projectm_pcm_add_float.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_uint, ctypes.c_int]
        self._lib.projectm_pcm_add_float.restype = None
        self._lib.projectm_opengl_render_frame.argtypes = [ctypes.c_void_p]
        self._lib.projectm_opengl_render_frame.restype = None
        if hasattr(self._lib, 'projectm_opengl_render_frame_fbo'):
            self._lib.projectm_opengl_render_frame_fbo.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            self._lib.projectm_opengl_render_frame_fbo.restype = None
        if hasattr(self._lib, 'projectm_set_texture_search_paths'):
            self._lib.projectm_set_texture_search_paths.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_char_p), ctypes.c_size_t]
            self._lib.projectm_set_texture_search_paths.restype = None
        # Callback registration functions (4.0+)
        if hasattr(self._lib, 'projectm_set_preset_switch_failed_event_callback'):
            self._lib.projectm_set_preset_switch_failed_event_callback.argtypes = [
                ctypes.c_void_p, _SwitchFailedCbType, ctypes.c_void_p
            ]
            self._lib.projectm_set_preset_switch_failed_event_callback.restype = None
        if hasattr(self._lib, 'projectm_set_preset_switch_requested_event_callback'):
            self._lib.projectm_set_preset_switch_requested_event_callback.argtypes = [
                ctypes.c_void_p, _SwitchRequestedCbType, ctypes.c_void_p
            ]
            self._lib.projectm_set_preset_switch_requested_event_callback.restype = None
        # Global log callback (4.2+)
        if hasattr(self._lib, 'projectm_set_log_callback'):
            self._lib.projectm_set_log_callback.argtypes = [
                _LogCbType, ctypes.c_bool, ctypes.c_void_p
            ]
            self._lib.projectm_set_log_callback.restype = None
        if hasattr(self._lib, 'projectm_set_log_level'):
            self._lib.projectm_set_log_level.argtypes = [ctypes.c_int, ctypes.c_bool]
            self._lib.projectm_set_log_level.restype = None

    def _install_log_callback(self) -> None:
        """Wire libprojectM's internal log into Python's logging system (global, one-time)."""
        global _global_log_cb
        if _global_log_cb is not None:
            return  # Already installed for this process
        if not hasattr(self._lib, 'projectm_set_log_callback'):
            return

        def _on_pm_log(message: bytes, level: int, _user_data) -> None:
            text = message.decode('utf-8', errors='replace').rstrip()
            py_level = _PM_TO_PY_LEVEL.get(level, logging.DEBUG)
            log.log(py_level, '[libprojectM] %s', text)

        _global_log_cb = _LogCbType(_on_pm_log)

        # Forward WARN+ always; include INFO/DEBUG only when Python logger is verbose
        pm_level = _PM_LOG_DEBUG if log.isEnabledFor(logging.DEBUG) else _PM_LOG_WARN
        if hasattr(self._lib, 'projectm_set_log_level'):
            self._lib.projectm_set_log_level(pm_level, False)
        self._lib.projectm_set_log_callback(_global_log_cb, False, None)

    @staticmethod
    def _make_load_proc():
        cb_type = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)

        def _resolve(name: bytes, _user_data) -> int:
            ptr = sdl2.SDL_GL_GetProcAddress(name)
            return ctypes.cast(ptr, ctypes.c_void_p).value or 0

        return cb_type(_resolve)

    @staticmethod
    def _make_gl_get_integerv():
        ptr = sdl2.SDL_GL_GetProcAddress(b'glGetIntegerv')
        if not ptr:
            raise RuntimeError('glGetIntegerv not available in active GL context')
        fn_type = ctypes.CFUNCTYPE(None, ctypes.c_uint, ctypes.POINTER(ctypes.c_int))
        return fn_type(ctypes.cast(ptr, ctypes.c_void_p).value)


class ProjectMEffect(BaseEffect):
    """Embedded projectM / MilkDrop preset effect."""

    NAME = 'ProjectM Presets'
    AUTHOR = 'unicorn-viz drop-in'
    TAGS = ['projectm', 'milkdrop', 'chill', 'groovy', 'energetic', 'intense', 'hard']
    # projectM is clocked by self.time: a speed change leaves it alone.
    SPEED_TIME_BIAS = 1.0
    SPEED_TIME_SCALE = 0.0
    PING_PONG_FRIENDS: list[str] = []
    HELP_ENTRIES = [
        ('ProjectM Presets', 'Ctrl+M', 'Open preset manager'),
        ('ProjectM Presets', '/', 'Enter manager search mode'),
        ('ProjectM Presets', 'Ctrl+Z', 'Undo last bulk manager change (moves quarantined files back)'),
        ('ProjectM Presets', 'Ctrl+Y / Ctrl+Shift+Z', 'Redo last bulk manager undo'),
        ('ProjectM Presets', 'Ctrl+N', 'Next preset'),
        ('ProjectM Presets', 'Ctrl+P', 'Previous preset'),
        ('ProjectM Presets', 'Ctrl+R', 'Random preset'),
        ('ProjectM Presets', 'Delete', 'Soft-delete selected preset to trash'),
        ('ProjectM Presets', 'Shift+Delete', 'Hard-delete selected preset (press twice: SURE?)'),
        ('ProjectM Presets', 'Q (in Excluded category)', 'Move selected preset to quarantine'),
        ('ProjectM Presets', 'Shift+Q (categories pane, Excluded/Disabled)', 'Quarantine every preset in that category (press twice: SURE?)'),
        ('ProjectM Presets', 'R (in Quarantined category)', 'Restore selected preset to its original path'),
        ('ProjectM Presets', 'Delete (in Quarantined category)', 'Permanently delete, no trash (press twice: SURE?)'),
    ]
    _TOKEN_RE = re.compile(r'[a-z0-9]+')

    #: Background-rebuild hand-off; class defaults keep partially built
    #: instances (tests, warm-up stubs) working without special-casing.
    _catalog_generation: int = 0
    _pending_catalog: tuple[list[_PresetCatalogItem], bool] | None = None

    #: Audit 2026-11-26 P2-23: a preset load compiles shaders synchronously
    #: on the render thread.  The start preset waits until the scene
    #: transition into this effect has ended (``_start_preset_pending``), and
    #: while the preset manager is open a selection change only arms a load
    #: that fires once the selection has been still for ``_PREVIEW_SETTLE_S``
    #: seconds, so a held Up/Down compiles only the preset it stops on.
    _PREVIEW_SETTLE_S = 0.15
    _clock = staticmethod(time.monotonic)
    _start_preset_pending: bool = False
    _preview_load_due: float | None = None
    #: True for an instance built while another instance of a different size
    #: (the on-air one) drives the shared bridge; see ``_bridge_owner``.
    _bridge_guest: bool = False

    def _init(self) -> None:
        self.parameters = {
            'speed': 1.0,
            'preset_duration': float(self.config.get('preset_duration', 20.0)),
            'beat_sensitivity': float(self.config.get('beat_sensitivity', 1.0)),
        }
        self._fallback_prog = self._make_program(_VERT, _FRAG_FALLBACK)
        self._fallback_vao, self._fallback_vbo = self._fullscreen_quad(self._fallback_prog)
        self._bridge: _ProjectMBridge | None = None
        self._preset_catalog: list[_PresetCatalogItem] = []
        self._preset_paths: list[Path] = []
        self._disabled_presets: set[str] = set()
        self._deleted_presets: set[str] = set()
        self._preset_index = 0
        # See _load_excluded_presets(): caches the parsed exclusion-list
        # keys so preset_catalog() (which runs on every manager keypress)
        # doesn't re-read and re-parse a multi-thousand-line file that
        # often. None means "not loaded yet"; invalidated to None again by
        # the two methods that write the file. Must be set before
        # refresh_preset_catalog() below, which reads it on a cold catalog.
        self._excluded_presets_cache: set[str] | None = None
        self._load_preset_state()

        # Fast path: use the pre-built catalog from warm_up() or the last refresh.
        # This skips the 10k-file disk scan on every effect switch.
        if _catalog_cache is not None:
            self._preset_catalog = _catalog_cache
            self._preset_paths = [item.path for item in self._preset_catalog if item.enabled]
            log.info('ProjectM using cached catalog: %d preset(s)', len(self._preset_catalog))
        else:
            self.refresh_preset_catalog(preserve_current=False)
        if self._preset_paths:
            self._preset_index = self.rng.integers(0, len(self._preset_paths)).item()
        self._preset_timer = 0.0
        # How long (seconds) the framebuffer has read as continuously one
        # flat color; _solid_color_check_time is the time.monotonic() of
        # the last sample, used to compute the per-render-call elapsed
        # time (render() doesn't receive dt). None means no sample has
        # been taken yet for the current preset.
        self._solid_color_duration: float = 0.0
        self._solid_color_check_time: float | None = None
        self._manager_preview_active = False
        # Reentrancy guard: refuse a second preset load inside the same
        # tick. Two independent triggers (this effect's own preset_duration
        # timer, an external caller such as auto-vj-01) landing in the same
        # frame would otherwise both fire, and the first preset swapped in
        # would never get a chance to run a single solid-color sample.
        # _update_tick increments once per update() call; render() reads
        # it without incrementing, so a load triggered from either method
        # in the same frame shares the same tick number.
        self._update_tick: int = 0
        self._preset_load_tick: int = -1
        # Preallocated once and reused for every solid-color sample --
        # _is_frame_solid_color() runs every render() frame, so a fresh
        # ctypes buffer per call would be a real per-frame allocation.
        self._color_sample_buf = (ctypes.c_uint8 * (self._COLOR_SAMPLE_SIZE ** 2 * 3))()
        # Set on every preset load, consumed by render(). Initialised here as
        # well because _load_current_preset() early-returns when no bridge or
        # no presets exist, and render() reads it unconditionally.
        self._prime_pending: int = 0
        self._active_label = 'projectM fallback'
        self._bass = 0.0
        self._mid = 0.0
        self._treble = 0.0
        self.failed_presets: dict[str, str] = {}

        owner = _live_bridge_owner()
        if owner is not None and (owner.width, owner.height) != (self.width, self.height):
            # A differently sized instance next to a live one is the effects
            # browser thumbnail (a scene switch builds at the canvas size).
            # It draws the fallback shader and leaves the native engine to
            # the on-air instance; update() hands it the bridge if that
            # instance goes away first.
            self._bridge_guest = True
            log.info('ProjectM: bridge in use on air; %dx%d instance draws the fallback',
                     self.width, self.height)
            return
        self._claim_bridge()

    def _claim_bridge(self) -> None:
        """Attach to (creating if needed) the shared bridge and own it.

        Arms the start preset rather than loading it; see
        ``_start_preset_pending``.  On failure the effect stays on the
        fallback shader.
        """
        global _bridge_owner
        self._bridge_guest = False
        try:
            library_hint = str(self.config.get('projectm_library', '')).strip()
            global _shared_bridge
            if _shared_bridge is None:
                _shared_bridge = _ProjectMBridge(library_hint)
                log.info('ProjectM bridge created')
            self._bridge = _shared_bridge
            self._bridge.configure(
                self.width,
                self.height,
                int(self.config.get('fps_hint', 60)),
                float(self.parameters['beat_sensitivity']),
                float(self.parameters['preset_duration']),
                bool(self.config.get('lock_preset', False)),
                bool(self.config.get('start_clean', False)),
                self._texture_dirs(),
            )
            self._bridge.install_event_callbacks(
                self._make_switch_failed_cb(),
                self._make_switch_requested_cb(),
            )
            _bridge_owner = weakref.ref(self)
            self._start_preset_pending = True
            log.info('ProjectMEffect ready with %d preset(s)', len(self._preset_paths))
        except Exception as exc:
            self._bridge = None
            self._active_label = 'projectM unavailable'
            log.warning('ProjectMEffect falling back to shader mode: %s', exc)

    @classmethod
    def _build_catalog_cache(cls, config: dict, *, source: str) -> None:
        """Populate the module-level ``_catalog_cache`` once (the 10k-file scan).

        Lock-guarded so the background prescan and the main-thread ``warm_up``
        can call it concurrently without double-scanning; whichever arrives
        first does the work, the other returns immediately.  No GL — pure
        config + disk reads via a throwaway stub instance.

        TEMPORARY (2026-09-12): timing breadcrumbs around each phase, added
        to chase a boot-time regression (this call measured under 0.1s run
        directly, but 8-15s inside a real boot) -- see the "call_start" line
        for the thread-dispatch gap (time.perf_counter() at the moment this
        function body actually begins executing vs. whenever
        prescan_catalog_async()/warm_up() asked for the thread/call), the
        "lock_wait" line for time spent blocked on _catalog_lock, and
        "state_load"/"scan" for the two phases inside it. Remove once the
        regression is found.
        """
        global _catalog_cache
        _t_enter = time.perf_counter()
        log.info('ProjectM %s: call_start thread=%s', source, threading.current_thread().name)
        with _catalog_lock:
            _t_locked = time.perf_counter()
            log.info('ProjectM %s: lock_wait %.3fs', source, _t_locked - _t_enter)
            if _catalog_cache is not None:
                log.info('ProjectM %s: already warm, skipping', source)
                return
            stub: ProjectMEffect = object.__new__(cls)
            stub.config = config
            stub._disabled_presets = set()
            stub._deleted_presets = set()
            # _init() sets this before its own catalog build; the stub never
            # runs _init(), and without it _load_excluded_presets() raised
            # AttributeError, both prescan and warm_up logged "catalog build
            # failed", and the first ProjectM activation walked every preset
            # file on the main thread at transition time (2026-09-05).
            stub._excluded_presets_cache = None
            try:
                stub._load_preset_state()
            except Exception as exc:
                log.warning('ProjectM %s: state load failed: %s', source, exc)
            _t_state = time.perf_counter()
            log.info('ProjectM %s: state_load %.3fs', source, _t_state - _t_locked)
            try:
                _catalog_cache = stub._build_preset_catalog()
                _t_scan = time.perf_counter()
                log.info('ProjectM %s: scan %.3fs', source, _t_scan - _t_state)
                log.info('ProjectM %s: catalog cached (%d entries)', source, len(_catalog_cache))
            except Exception as exc:
                log.warning('ProjectM %s: catalog build failed: %s', source, exc)

    @classmethod
    def prescan_catalog_async(cls, config: dict) -> None:
        """Build the preset catalog on a background thread at app startup.

        Called before the splash screen so the ~10k-file preset scan (the
        non-GL half of ``warm_up``) overlaps the splash instead of stalling
        boot after it.  The GL bridge half stays in ``warm_up`` on the main
        thread.  Mirrors ``ImageShowcase.prefetch_async``.
        """
        if _catalog_cache is not None:
            return
        # TEMPORARY (2026-09-12): see _build_catalog_cache's docstring.
        log.info('ProjectM prescan: thread.start() called')
        threading.Thread(
            target=cls._build_catalog_cache,
            args=(config,),
            kwargs={'source': 'prescan'},
            daemon=True,
            name='projectm-prescan',
        ).start()

    @classmethod
    def warm_up(cls, ctx: moderngl.Context, width: int, height: int, config: dict) -> None:
        """Pre-build the preset catalog and create the shared bridge at app startup.

        Called by app.py during the effect-warmup phase (same hook as
        ``ImageShowcase.warm_cache``).  After this returns the first
        ``_init()`` call on this class is near-instant: it finds both the
        catalog already cached and the bridge already alive, eliminating the
        disk-scan and GL-context-creation lag that previously caused a
        visible freeze when the VJ switched to ProjectM.

        Safe to call multiple times; returns immediately if already warm.
        """
        global _shared_bridge, _catalog_cache

        if _catalog_cache is not None and _shared_bridge is not None:
            log.debug('ProjectM warm_up: already warm, skipping')
            return

        # Build + cache the full preset catalog (the expensive 10k-file scan).
        # This half is pure disk I/O and can run ahead of time on a background
        # thread — see prescan_catalog_async(), kicked off during the splash.
        # When it did, this call finds the cache already populated and only the
        # GL bridge below (which must stay on this, the GL, thread) remains.
        # TEMPORARY (2026-09-12): see _build_catalog_cache's docstring.
        _t_warmup0 = time.perf_counter()
        cls._build_catalog_cache(config, source='warm_up')
        log.info('ProjectM warm_up: catalog phase %.3fs', time.perf_counter() - _t_warmup0)

        # Create the shared libprojectM bridge and pre-load one preset so the
        # GLSL compiler has already run before the first visible frame.
        _t_bridge0 = time.perf_counter()
        if _shared_bridge is None:
            library_hint = str(config.get('projectm_library', '')).strip()
            try:
                _shared_bridge = _ProjectMBridge(library_hint)
                fps_hint = int(config.get('fps_hint', 60))
                # Throwaway stub only to reuse the config-driven texture-dir
                # resolution (no GL, no disk beyond path building).
                dir_stub: ProjectMEffect = object.__new__(cls)
                dir_stub.config = config
                _shared_bridge.configure(
                    width, height, fps_hint,
                    float(config.get('beat_sensitivity', 1.0)),
                    float(config.get('preset_duration', 20.0)),
                    bool(config.get('lock_preset', False)),
                    bool(config.get('start_clean', False)),
                    dir_stub._texture_dirs(),
                )
                enabled = [item.path for item in _catalog_cache if item.enabled] if _catalog_cache else []
                if enabled:
                    _shared_bridge.load_preset(str(enabled[0]), False)
                    log.info('ProjectM warm_up: bridge hot-standby ready (preset: %s)', enabled[0].name)
                else:
                    log.info('ProjectM warm_up: bridge ready (no presets to pre-load)')
            except Exception as exc:
                log.warning('ProjectM warm_up: bridge creation failed: %s', exc)
                _shared_bridge = None
        # TEMPORARY (2026-09-12): see _build_catalog_cache's docstring.
        log.info('ProjectM warm_up: bridge phase %.3fs', time.perf_counter() - _t_bridge0)

    @property
    def current_label(self) -> str:
        return self._active_label

    def _preset_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        preset_dir = str(self.config.get('preset_dir', '')).strip()
        if preset_dir:
            dirs.append(Path(preset_dir).expanduser())
        preset_dirs = str(self.config.get('preset_dirs', '')).strip()
        if preset_dirs:
            dirs.extend(Path(token.strip()).expanduser() for token in preset_dirs.split(',') if token.strip())
        dirs.append(Path(__file__).parent / 'presets')

        out: list[Path] = []
        seen: set[str] = set()
        for d in dirs:
            key = str(d.resolve()) if d.exists() else str(d)
            if key in seen:
                continue
            seen.add(key)
            if d.is_dir():
                out.append(d)
        return out

    def _texture_dirs(self) -> list[str]:
        raw = self.config.get('texture_dirs', '')
        if isinstance(raw, list):
            return [t.strip() for t in raw if str(t).strip()]
        out = [token.strip() for token in str(raw).split(',') if token.strip()]
        return out

    def _exclude_dirs(self) -> frozenset[str]:
        """Return a frozenset of lowercased directory name fragments to exclude from scanning."""
        raw = self.config.get('exclude_dirs', ['! Transition'])
        if isinstance(raw, list):
            return frozenset(s.strip().lower() for s in raw if str(s).strip())
        return frozenset(s.strip().lower() for s in str(raw).split(',') if s.strip())

    def _preset_state_file(self) -> Path:
        """Return the canonical persisted projectM manager state file path."""
        return self._runtime_preset_state_file()

    def _legacy_preset_state_file(self) -> Path:
        """Return the legacy on-drop-in state file path."""
        return Path(__file__).parent / 'preset_manager_state.json'

    def _runtime_preset_state_file(self) -> Path:
        """Return the runtime state file path for projectM manager state.

        ``APP_ROOT/runtime/projectm/preset_manager_state.json`` exactly as
        before, unless that cannot be written (an rpm/deb prefix or an
        all-users Windows install, tools audit A-P2-13): core's
        ``resolve_writable_path`` then puts it under the per-user state
        folder.  The undo snapshots in ``states/`` follow it.
        """
        return _writable_state_file()

    @staticmethod
    def _load_state_payload(path: Path) -> dict[str, object] | None:
        """Load and validate a projectM state payload from one JSON file."""
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning('ProjectM preset state load failed (%s): %s', path, exc)
            return None
        if not isinstance(payload, dict):
            log.warning('ProjectM preset state payload is not a JSON object: %s', path)
            return None
        return payload

    @staticmethod
    def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
        """Write JSON payload atomically to reduce corruption risk on interruption."""
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, indent=2, sort_keys=True) + '\n'
        tmp_file = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=path.parent,
                prefix=f'.{path.name}.',
                suffix='.tmp',
                delete=False,
            ) as handle:
                tmp_file = Path(handle.name)
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_file, path)
        finally:
            if tmp_file is not None and tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass

    def _migrate_legacy_state_if_needed(self) -> None:
        """Migrate legacy preset-manager state into runtime state location."""
        runtime_state_file = self._runtime_preset_state_file()
        if runtime_state_file.exists():
            return
        if _writable_state_file() != APP_ROOT / _STATE_REL:
            # Read-only install: never copy the shipped file into the
            # per-user folder; _load_preset_state() reads it in place.
            return
        legacy_state_file = self._legacy_preset_state_file()
        if not legacy_state_file.exists():
            return
        payload = self._load_state_payload(legacy_state_file)
        if payload is None:
            return
        try:
            self._write_json_atomic(runtime_state_file, payload)
            log.info(
                'ProjectM preset state migrated: %s -> %s',
                legacy_state_file,
                runtime_state_file,
            )
        except OSError as exc:
            log.warning('ProjectM preset state migration failed: %s', exc)

    def _preset_trash_dir(self) -> Path:
        """Return path to the soft-delete trash directory (Delete key, manual).

        Not to be confused with quarantine/ (see ``_quarantine_dir``) --
        trash is a flat, non-restorable-via-UI holding area for manually
        deleted presets; quarantine preserves relative path structure and
        supports 'r' to restore a preset back to its original location.
        """
        return Path(__file__).parent / 'preset-trash'

    def _preset_states_dir(self) -> Path:
        """Return path to timestamped manager state snapshots for undo.

        Beside the manager state file under the app's runtime directory.
        Through 0.12.10 they were written into the drop-in's own ``states/``,
        leaving untracked files in the submodule after any bulk
        enable/disable (audit 2026-11-26 P2-21); that directory is now
        git-ignored and no longer read, so undo history from before the
        move is not carried over.
        """
        return self._runtime_preset_state_file().parent / 'states'

    def _write_state_snapshot(
        self,
        prefix: str,
        action: str,
        moves: list[dict[str, object]] | None = None,
        state: tuple[set[str], set[str]] | None = None,
    ) -> Path | None:
        """Persist manager state under the given snapshot prefix.

        ``state`` is (disabled, deleted) to record instead of the current
        sets.  ``moves`` lists files the snapshotted action moved, each
        ``{'from': original, 'to': moved-to, 'excluded': bool}``; restoring
        the snapshot moves every ``to`` back to its ``from`` (audit
        2026-11-26 P2-20: undo used to restore the state and leave the files
        where the action had put them).
        """
        states_dir = self._preset_states_dir()
        try:
            states_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning('ProjectM state snapshot dir create failed: %s', exc)
            return None

        action_token = re.sub(r'[^a-z0-9_-]+', '-', action.strip().lower()) or 'bulk'
        ts = datetime.now(timezone.utc)
        timestamp = ts.strftime('%Y%m%dT%H%M%S-%fZ')
        snapshot_path = states_dir / f'{prefix}-{timestamp}-{action_token}.json'
        disabled, deleted = state if state is not None else (
            self._disabled_presets, self._deleted_presets)
        payload: dict[str, object] = {
            'version': 1,
            'created_at_utc': ts.isoformat(),
            'action': action_token,
            'disabled_presets': sorted(disabled),
            'deleted_presets': sorted(deleted),
        }
        if moves:
            payload['moves'] = moves
        try:
            self._write_json_atomic(snapshot_path, payload)
        except OSError as exc:
            log.warning('ProjectM state snapshot save failed: %s', exc)
            return None
        return snapshot_path

    def _prune_snapshot_family(self, prefix: str, keep: int = 100) -> None:
        """Retain at most keep snapshots for one snapshot family prefix."""
        states_dir = self._preset_states_dir()
        snapshots = sorted(states_dir.glob(f'{prefix}-*.json'))
        if len(snapshots) <= keep:
            return
        for old_path in snapshots[:-keep]:
            try:
                old_path.unlink()
            except OSError:
                pass

    def _clear_snapshot_family(self, prefix: str) -> None:
        """Remove all snapshots in one family prefix."""
        states_dir = self._preset_states_dir()
        for path in states_dir.glob(f'{prefix}-*.json'):
            try:
                path.unlink()
            except OSError:
                pass

    def _snapshot_bulk_state(
        self,
        action: str,
        moves: list[dict[str, object]] | None = None,
        state: tuple[set[str], set[str]] | None = None,
    ) -> None:
        """Persist state before a bulk operation (see ``_write_state_snapshot``)."""
        if self._write_state_snapshot('state', action, moves, state) is None:
            return
        # Any new bulk edit invalidates the redo chain.
        self._clear_snapshot_family('redo')
        self._prune_snapshot_family('state', keep=100)

    @staticmethod
    def _read_snapshot(snapshot_path: Path) -> dict | None:
        """Parse one snapshot file; None when unreadable or malformed."""
        try:
            payload = json.loads(snapshot_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if not isinstance(payload.get('disabled_presets', []), list) \
                or not isinstance(payload.get('deleted_presets', []), list):
            return None
        moves = payload.get('moves', [])
        if not isinstance(moves, list) or not all(
            isinstance(m, dict) and isinstance(m.get('from'), str) and isinstance(m.get('to'), str)
            for m in moves
        ):
            return None
        return payload

    def _restore_state_from_snapshot(self, snapshot_path: Path, payload: dict) -> tuple[str, str]:
        """Load manager state from one parsed snapshot.

        Returns (action, filename).
        """
        disabled = payload.get('disabled_presets', [])
        deleted = payload.get('deleted_presets', [])
        self._disabled_presets = {str(p).strip() for p in disabled if str(p).strip()}
        self._deleted_presets = {str(p).strip() for p in deleted if str(p).strip()}
        self._save_preset_state()
        self.refresh_preset_catalog()

        if self._bridge is not None:
            if self._preset_paths:
                self._load_current_preset(False)
            else:
                self._bridge.load_preset('idle://', False)
                self._active_label = 'idle://'

        action = str(payload.get('action', 'bulk')).strip() or 'bulk'
        return action, snapshot_path.name

    @staticmethod
    def _in_dir(path: Path, root: Path) -> bool:
        """True when ``path`` lies inside ``root``; its final component (a
        preset may be a symlink) is not followed."""
        if path.name in ('', '.', '..'):
            return False
        try:
            (path.parent.resolve() / path.name).relative_to(root.resolve())
        except (ValueError, OSError):
            return False
        return True

    def _in_preset_dirs(self, path: Path) -> bool:
        """True for a preset file path inside presets/ or quarantine/."""
        return path.suffix.lower() in {'.milk', '.prjm'} and any(
            self._in_dir(path, root)
            for root in (self._default_presets_root(), self._quarantine_dir())
        )

    def _move_files_back(self, moves: list[dict[str, object]]) -> str | None:
        """Move every ``to`` back to its ``from``; None on success, else why not.

        All moves are checked before any happens: both ends inside presets/
        or quarantine/, the file still at ``to``, nothing at ``from``.  Each
        move is one rename (no copy, never an overwrite); if one fails, the
        files already moved are put back.  Exclusion-list entries follow the
        file (see ``quarantine_category``).
        """
        plan: list[tuple[Path, Path, bool]] = []
        seen: set[Path] = set()
        for move in moves:
            back, now = Path(str(move['from'])), Path(str(move['to']))
            if not (self._in_preset_dirs(back) and self._in_preset_dirs(now)):
                return f'{now.name} is outside the preset folders'
            if not (now.exists() or now.is_symlink()):
                return f'{now.name} is no longer in {now.parent.name}/'
            if back in seen or back.exists() or back.is_symlink():
                return f'a file is already at {back.parent.name}/{back.name}'
            seen.add(back)
            plan.append((now, back, bool(move.get('excluded', False))))
        done: list[tuple[Path, Path]] = []
        try:
            for now, back, _excluded in plan:
                back.parent.mkdir(parents=True, exist_ok=True)
                os.rename(now, back)
                done.append((now, back))
        except OSError as exc:
            for now, back in reversed(done):
                try:
                    os.rename(back, now)
                except OSError as undo_exc:
                    log.warning('ProjectM: could not put %s back: %s', back, undo_exc)
            return f'move failed: {exc}'
        presets_root = self._default_presets_root()
        for now, back, excluded in plan:
            if not excluded:
                continue
            if self._in_dir(back, presets_root):
                self._save_excluded_preset_entry(back)
            else:
                self._remove_excluded_preset_entry(self._exclusion_key(now))
        for _now, back, _excluded in plan:
            log.info('ProjectM preset moved back: %s', back)
        return None

    def _step_snapshot(self, family: str, counter: str, counter_action: str,
                       verb: str) -> str | None:
        """Restore the newest ``family`` snapshot, first saving the current
        state as a ``counter`` snapshot so the step can be reversed.

        Files the snapshotted action moved are moved back first; when any
        cannot be, nothing changes, the snapshot is kept and the reason is
        returned as ``'refused: ...'``.
        """
        states_dir = self._preset_states_dir()
        snapshots = sorted(states_dir.glob(f'{family}-*.json'), reverse=True)
        for snapshot_path in snapshots:
            payload = self._read_snapshot(snapshot_path)
            if payload is None:
                try:
                    snapshot_path.unlink()
                except OSError:
                    pass
                continue
            moves = payload.get('moves', [])
            refusal = self._move_files_back(moves) if moves else None
            if refusal is not None:
                log.warning('ProjectM %s refused (%s): %s', verb, snapshot_path.name, refusal)
                return f'refused: {refusal}'
            reverse = [
                {'from': m['to'], 'to': m['from'], 'excluded': bool(m.get('excluded', False))}
                for m in moves
            ]
            self._write_state_snapshot(counter, counter_action, reverse or None)
            if moves:
                # The cached walk has no record of a file that came back.
                self.rescan_preset_files()
            restored_action, restored_from = self._restore_state_from_snapshot(
                snapshot_path, payload)
            try:
                snapshot_path.unlink()
            except OSError:
                pass
            self._prune_snapshot_family(counter, keep=100)
            log.info('ProjectM %s: %s (%s)', verb, restored_action, restored_from)
            return f'{restored_action} ({restored_from})'
        return None

    def undo_last_bulk_state_change(self) -> str | None:
        """Restore the most recent bulk state snapshot and return a summary.

        A bulk move (Shift+Q) is undone by moving its files back.
        """
        return self._step_snapshot('state', 'redo', 'redo-step', 'undo')

    def redo_last_bulk_state_change(self) -> str | None:
        """Re-apply the most recently undone bulk state snapshot."""
        return self._step_snapshot('redo', 'state', 'undo-redo-step', 'redo')

    def _load_preset_state(self) -> None:
        """Load persisted disabled/deleted preset state from disk."""
        self._migrate_legacy_state_if_needed()
        state_file = self._preset_state_file()
        if not state_file.exists():
            legacy_state_file = self._legacy_preset_state_file()
            if legacy_state_file != state_file and legacy_state_file.exists():
                state_file = legacy_state_file
            else:
                return
        payload = self._load_state_payload(state_file)
        if payload is None:
            return

        disabled = payload.get('disabled_presets', [])
        deleted = payload.get('deleted_presets', [])
        if isinstance(disabled, list):
            self._disabled_presets = {str(p).strip() for p in disabled if str(p).strip()}
        else:
            # Audit 2026-11-26 P3-43: was ignored silently, then overwritten
            # by the next save.
            log.warning('ProjectM preset state: disabled_presets is not a list, '
                        'ignored: %s', state_file)
        if isinstance(deleted, list):
            self._deleted_presets = {str(p).strip() for p in deleted if str(p).strip()}
        else:
            log.warning('ProjectM preset state: deleted_presets is not a list, '
                        'ignored: %s', state_file)

    def _save_preset_state(self) -> None:
        """Persist disabled/deleted preset state for future sessions."""
        state_file = self._preset_state_file()
        payload = {
            'version': 1,
            'disabled_presets': sorted(self._disabled_presets),
            'deleted_presets': sorted(self._deleted_presets),
        }
        try:
            self._write_json_atomic(state_file, payload)
        except OSError as exc:
            log.warning('ProjectM preset state save failed: %s', exc)

    @classmethod
    def _infer_tags(
        cls,
        category_parts: tuple[str, ...],
        display_name: str,
    ) -> tuple[str, ...]:
        """Infer lightweight tags from category folders and filename tokens."""
        tags: set[str] = set()
        for part in category_parts:
            for token in cls._TOKEN_RE.findall(part.lower()):
                tags.add(token)
        for token in cls._TOKEN_RE.findall(display_name.lower()):
            if len(token) >= 4:
                tags.add(token)
        return tuple(sorted(tags))

    def _scan_preset_files(self) -> list[tuple[Path, Path, str]]:
        """Walk the preset roots once and cache ``(path, root, abs_path)``.

        This is the expensive part -- ~10,000 files plus a ``resolve()``
        syscall each, which measured **11 seconds** on the owner's rig.  It
        used to run on every catalog refresh, including the ones triggered
        by disabling or trashing a single preset from a hotkey, freezing the
        whole app mid-set each time.

        Nothing on disk changes when a preset is disabled -- only the
        filters do -- so the walk is cached here and
        ``_build_preset_catalog()`` re-applies state to it in memory.  Call
        ``rescan_preset_files()`` when the presets on disk really did
        change.
        """
        global _file_scan_cache
        if _file_scan_cache is not None:
            return _file_scan_cache
        scanned: list[tuple[Path, Path, str]] = []
        for root in self._preset_dirs():
            for path in root.rglob('*'):
                if path.suffix.lower() not in {'.milk', '.prjm'}:
                    continue
                scanned.append((path, root, str(path.resolve())))
        log.info('ProjectM preset scan: walked %d preset file(s)', len(scanned))
        _file_scan_cache = scanned
        return scanned

    def rescan_preset_files(self) -> None:
        """Drop the cached filesystem walk so the next build re-reads disk."""
        global _file_scan_cache
        _file_scan_cache = None

    def _build_preset_catalog(self) -> list[_PresetCatalogItem]:
        """Build catalog entries by applying current state to the file scan."""
        exclude = self._exclude_dirs()
        excluded_presets = self._load_excluded_presets()
        # Hoisted out of the loop below: _exclusion_key_for_abs() otherwise
        # recomputes _dropin_root() (a Path.resolve() syscall) once per
        # scanned preset -- measured ~159ms for a ~10,000-preset library
        # instead of a fraction of a ms.
        dropin_root_posix = self._dropin_root().as_posix()
        entries: list[_PresetCatalogItem] = []
        for path, root, abs_path in self._scan_preset_files():
            if any(part.lower() in exclude for part in path.parts):
                continue
            if self._exclusion_key_for_abs(abs_path, dropin_root_posix) in excluded_presets:
                continue
            if abs_path in self._deleted_presets:
                continue

            rel = path.relative_to(root)
            rel_parts = rel.parts
            if len(rel_parts) >= 2:
                pack_name = rel_parts[0]
                category_parts = tuple(rel_parts[1:-1])
            else:
                pack_name = root.name
                category_parts = tuple(rel_parts[:-1])
            display_name = path.stem
            tags = self._infer_tags(category_parts, display_name)

            entries.append(
                _PresetCatalogItem(
                    path=path,
                    display_name=display_name,
                    pack_name=pack_name,
                    category_path=category_parts,
                    tags=tags,
                    enabled=abs_path not in self._disabled_presets,
                )
            )

        if exclude:
            log.info('ProjectM preset scan: excluded dirs matching %s', sorted(exclude))
        if excluded_presets:
            log.info('ProjectM preset scan: skipped %d excluded preset(s)', len(excluded_presets))
        return sorted(
            entries,
            key=lambda item: (
                item.pack_name.lower(),
                item.category_path,
                item.display_name.lower(),
            ),
        )

    def refresh_preset_catalog(
        self,
        preserve_current: bool = True,
        *,
        background: bool = False,
    ) -> None:
        """Rebuild manager catalog and enabled playback list from current state.

        With ``background=True`` the rebuild runs on a worker thread and the
        result is swapped in at the top of the next ``update()``.  The build
        is pure computation over a cached file scan, so the render thread
        only pays for the swap.  Callers needing the catalog immediately
        must leave this False.
        """
        if background:
            with _catalog_lock:
                self._catalog_generation += 1
                generation = self._catalog_generation
            threading.Thread(
                target=self._refresh_catalog_worker,
                args=(preserve_current, generation),
                name='projectm-catalog',
                daemon=True,
            ).start()
            return
        self._apply_preset_catalog(self._build_preset_catalog(), preserve_current)

    def _refresh_catalog_worker(self, preserve_current: bool, generation: int) -> None:
        """Build the catalog off-thread; hand it to update() to install."""
        try:
            catalog = self._build_preset_catalog()
        except Exception as exc:
            log.warning('ProjectM background catalog refresh failed: %s', exc)
            return
        with _catalog_lock:
            if generation != self._catalog_generation:
                return  # a newer request superseded this one mid-build
            self._pending_catalog = (catalog, preserve_current)

    def _install_pending_catalog(self) -> None:
        """Apply a completed background rebuild.  Render thread only."""
        with _catalog_lock:
            pending = self._pending_catalog
            self._pending_catalog = None
        if pending is not None:
            self._apply_preset_catalog(*pending)

    def _apply_preset_catalog(
        self,
        catalog: list[_PresetCatalogItem],
        preserve_current: bool = True,
    ) -> None:
        """Install a built catalog and re-point the playback index."""
        current_path: Path | None = None
        if preserve_current and self._preset_paths:
            current_path = self._preset_paths[self._preset_index % len(self._preset_paths)]

        self._preset_catalog = catalog
        global _catalog_cache
        _catalog_cache = self._preset_catalog
        self._preset_paths = [item.path for item in self._preset_catalog if item.enabled]

        if not self._preset_paths:
            self._preset_index = 0
            return

        if current_path is not None:
            for idx, path in enumerate(self._preset_paths):
                if path == current_path:
                    self._preset_index = idx
                    return

        self._preset_index = self._preset_index % len(self._preset_paths)

    @staticmethod
    def _category_key(parts: tuple[str, ...]) -> str:
        """Render a category path tuple as a slash-separated category key."""
        if not parts:
            return '(uncategorized)'
        return '/'.join(parts)

    @staticmethod
    def _normalize_category(category: str) -> tuple[str, ...]:
        """Normalize a user-provided category expression into tuple tokens."""
        normalized = category.strip().strip('/').lower()
        if normalized in {'', '(uncategorized)', 'uncategorized'}:
            return tuple()
        return tuple(token for token in normalized.split('/') if token)

    def _category_matches(
        self,
        item: _PresetCatalogItem,
        category_parts: tuple[str, ...],
    ) -> bool:
        """Return True when item is inside category_parts (subtree match)."""
        item_norm = tuple(part.lower() for part in item.category_path)
        if not category_parts:
            return not item_norm
        if len(item_norm) < len(category_parts):
            return False
        return item_norm[: len(category_parts)] == category_parts

    def list_preset_categories(self) -> dict[str, int]:
        """Return category key -> preset count for all discovered presets."""
        counts: dict[str, int] = {}
        for item in self._preset_catalog:
            key = self._category_key(item.category_path)
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda pair: pair[0].lower()))

    def preset_catalog(self) -> list[dict[str, object]]:
        """Return a serializable snapshot of projectM preset catalog entries.

        Appends three synthetic sections after the real catalog -- Excluded,
        Quarantined, Disabled -- each only when non-empty. CatalogBrowser
        derives its category tabs purely from whatever category_key values
        are present across the fed-in entries (see unicornviz/
        catalog_browser.py), so simply including these is enough for them
        to show up as selectable categories; their '! ' prefix (same
        convention as _exclude_dirs()'s '! Transition' default) keeps them
        out of the '(all)' aggregate and visually apart from real,
        path-derived categories.
        """
        entries: list[dict[str, object]] = [
            {
                'path': str(item.path),
                'display_name': item.display_name,
                'pack_name': item.pack_name,
                'category_path': list(item.category_path),
                'category_key': self._category_key(item.category_path),
                'tags': list(item.tags),
                'enabled': item.enabled,
            }
            for item in self._preset_catalog
        ]

        # Iterate a snapshot, not `entries` itself -- appending to the list
        # we're iterating would also visit (and re-duplicate) each newly
        # appended copy, since those are disabled too.
        for entry in list(entries):
            if not entry['enabled']:
                entries.append({**entry, 'category_key': self.DISABLED_CATEGORY})

        # Hoisted out of the loop below: _dropin_root() resolves a real
        # filesystem path (Path.resolve() is a syscall) and never changes
        # within one call -- calling it once per excluded entry measured
        # at ~150ms for a ~7,700-entry exclusion list instead of ~1ms.
        # String ops, not Path construction: building a Path object (and
        # resolving its .stem) per excluded entry measured as most of this
        # method's remaining cost even after hoisting _dropin_root() out of
        # the loop -- ~7,700 Path() constructions adds up when this runs on
        # every manager keypress.
        # .as_posix(), not str(): key is always forward-slash (see
        # _exclusion_key), so str() would mix native separators with it on
        # Windows (backslash root + forward-slash suffix). A pure-forward-
        # slash path string re-parses correctly on any platform later
        # (e.g. quarantine_preset()'s Path(path_str)) -- Windows accepts
        # '/' as a separator when parsing, just doesn't produce it itself.
        dropin_root_posix = self._dropin_root().as_posix()
        for key in sorted(self._load_excluded_presets()):
            name = key.rsplit('/', 1)[-1]
            dot = name.rfind('.')
            entries.append({
                'path': f'{dropin_root_posix}/{key}',
                'display_name': name[:dot] if dot > 0 else name,
                'pack_name': '',
                'category_path': [],
                'category_key': self.EXCLUDED_CATEGORY,
                'tags': [],
                'enabled': False,
                'kind': 'excluded',
            })

        for qpath in self._scan_quarantine_files():
            entries.append({
                'path': str(qpath),
                'display_name': qpath.stem,
                'pack_name': '',
                'category_path': [],
                'category_key': self.QUARANTINE_CATEGORY,
                'tags': [],
                'enabled': False,
                'kind': 'quarantined',
            })

        return entries

    def enable_all_presets(self) -> int:
        """Enable all known presets and return the enabled count."""
        if self._disabled_presets:
            self._snapshot_bulk_state('enable-all')
            log.info('ProjectM: enabled all (%d preset(s) re-enabled)', len(self._disabled_presets))
        self._disabled_presets.clear()
        self._save_preset_state()
        self.refresh_preset_catalog()
        return len(self._preset_paths)

    def disable_all_presets(self) -> int:
        """Disable all known presets and return the remaining enabled count."""
        next_disabled = {str(item.path.resolve()) for item in self._preset_catalog}
        if next_disabled != self._disabled_presets:
            self._snapshot_bulk_state('disable-all')
            self._disabled_presets = next_disabled
            self._save_preset_state()
            self.refresh_preset_catalog()
            log.info('ProjectM: disabled all (%d preset(s) now disabled)', len(self._disabled_presets))
        return len(self._preset_paths)

    def set_presets_enabled(self, preset_paths: list[str], enabled: bool) -> int:
        """Set enabled state for specific presets by absolute path strings."""
        normalized = {str(Path(p).resolve()) for p in preset_paths if str(p).strip()}
        if not normalized:
            return len(self._preset_paths)

        changed = False
        changed_count = 0
        for item in self._preset_catalog:
            path_key = str(item.path.resolve())
            if path_key not in normalized:
                continue
            if enabled:
                if path_key in self._disabled_presets:
                    self._disabled_presets.discard(path_key)
                    changed = True
                    changed_count += 1
            else:
                if path_key not in self._disabled_presets:
                    self._disabled_presets.add(path_key)
                    changed = True
                    changed_count += 1

        if changed:
            self._save_preset_state()
            self.refresh_preset_catalog()
            log.info(
                'ProjectM: %s %d preset(s)',
                'enabled' if enabled else 'disabled',
                changed_count,
            )
        return len(self._preset_paths)

    def enable_category(self, category: str) -> int:
        """Enable all presets inside one category subtree; return enabled count."""
        category_parts = self._normalize_category(category)
        changed = False
        changed_count = 0
        for item in self._preset_catalog:
            if self._category_matches(item, category_parts):
                path_key = str(item.path.resolve())
                if path_key in self._disabled_presets:
                    if not changed:
                        self._snapshot_bulk_state('enable-category')
                    self._disabled_presets.discard(path_key)
                    changed = True
                    changed_count += 1
        if changed:
            self._save_preset_state()
            self.refresh_preset_catalog()
            log.info('ProjectM: enabled category %s (%d preset(s))', category, changed_count)
        return len(self._preset_paths)

    def disable_category(self, category: str) -> int:
        """Disable all presets inside one category subtree; return enabled count."""
        category_parts = self._normalize_category(category)
        changed = False
        changed_count = 0
        for item in self._preset_catalog:
            if self._category_matches(item, category_parts):
                path_key = str(item.path.resolve())
                if path_key not in self._disabled_presets:
                    if not changed:
                        self._snapshot_bulk_state('disable-category')
                    self._disabled_presets.add(path_key)
                    changed = True
                    changed_count += 1
        if changed:
            self._save_preset_state()
            self.refresh_preset_catalog()
            log.info('ProjectM: disabled category %s (%d preset(s))', category, changed_count)
        return len(self._preset_paths)

    def isolate_category(self, category: str) -> int:
        """Enable only one category subtree and disable everything else."""
        category_parts = self._normalize_category(category)
        next_disabled: set[str] = set()
        for item in self._preset_catalog:
            path_key = str(item.path.resolve())
            if not self._category_matches(item, category_parts):
                next_disabled.add(path_key)
        if next_disabled != self._disabled_presets:
            self._snapshot_bulk_state('isolate-category')
            self._disabled_presets = next_disabled
            self._save_preset_state()
            self.refresh_preset_catalog()
            log.info(
                'ProjectM: isolated category %s (%d preset(s) disabled elsewhere)',
                category, len(next_disabled),
            )
        return len(self._preset_paths)

    def delete_preset(self, index: int | None = None, permanent: bool = False) -> str | None:
        """Delete one preset by enabled-list index (defaults to current preset)."""
        if not self._preset_paths:
            return None

        target_index = self._preset_index if index is None else int(index)
        target_path = self._preset_paths[target_index % len(self._preset_paths)]
        target_key = str(target_path.resolve())

        try:
            if permanent:
                target_path.unlink()
            else:
                trash_dir = self._preset_trash_dir()
                trash_dir.mkdir(parents=True, exist_ok=True)
                destination = trash_dir / target_path.name
                suffix = 1
                while destination.exists():
                    destination = trash_dir / f'{target_path.stem}-{suffix}{target_path.suffix}'
                    suffix += 1
                shutil.move(str(target_path), str(destination))
        except OSError as exc:
            log.warning('ProjectM preset delete failed: %s', exc)
            return None

        self._deleted_presets.add(target_key)
        self._disabled_presets.discard(target_key)
        self._save_preset_state()
        # Prune the playback list right here so the advance below is correct,
        # then rebuild the full catalog off-thread.  Rebuilding inline is what
        # froze the whole app mid-set on this exact keypress.
        self._preset_paths = [
            path for path in self._preset_paths
            if str(path.resolve()) != target_key
        ]
        self._preset_index = (
            self._preset_index % len(self._preset_paths) if self._preset_paths else 0
        )
        self.refresh_preset_catalog(background=True)

        if self._bridge is not None:
            if self._preset_paths:
                self._load_current_preset(False)
            else:
                self._bridge.load_preset('idle://', False)
                self._active_label = 'idle://'

        return target_path.stem

    def delete_presets(self, preset_paths: list[str], permanent: bool = False) -> int:
        """Delete multiple presets by absolute path strings; returns deleted count."""
        targets = {str(Path(p).resolve()) for p in preset_paths if str(p).strip()}
        if not targets:
            return 0

        deleted_count = 0
        for item in list(self._preset_catalog):
            # Match on the resolved path, but act on the catalog entry itself:
            # for a preset that is a symlink, resolving first deleted (or
            # moved) the real file somewhere else and left the link dangling
            # (audit 2026-11-26, P1-1).  Only the link is ours to remove.
            source = item.path
            source_key = str(source.resolve())
            if source_key not in targets:
                continue
            try:
                if permanent:
                    source.unlink()
                else:
                    trash_dir = self._preset_trash_dir()
                    trash_dir.mkdir(parents=True, exist_ok=True)
                    destination = trash_dir / source.name
                    suffix = 1
                    while destination.exists() or destination.is_symlink():
                        destination = trash_dir / f'{source.stem}-{suffix}{source.suffix}'
                        suffix += 1
                    if source.is_symlink():
                        # Move the link, not what it points at (shutil.move
                        # copies the target when the trash is on another
                        # filesystem).
                        destination.symlink_to(source.readlink())
                        source.unlink()
                    else:
                        shutil.move(str(source), str(destination))
            except OSError as exc:
                log.warning('ProjectM preset delete failed: %s', exc)
                continue

            self._deleted_presets.add(source_key)
            self._disabled_presets.discard(source_key)
            deleted_count += 1
            log.info(
                'ProjectM preset %s: %s',
                'permanently deleted' if permanent else 'moved to trash',
                source.name,
            )

        if deleted_count <= 0:
            return 0

        self._save_preset_state()
        self.refresh_preset_catalog()

        if self._bridge is not None:
            if self._preset_paths:
                self._load_current_preset(False)
            else:
                self._bridge.load_preset('idle://', False)
                self._active_label = 'idle://'

        return deleted_count

    def _load_start_preset(self) -> None:
        if self._bridge is None:
            return
        # Runs once the transition into the effect has ended (P2-23), with
        # the previous preset already on screen, so it blends like any other
        # preset change instead of cutting.
        smooth = bool(self.config.get('smooth_transition', True))
        start_preset = str(self.config.get('start_preset', '')).strip()
        if start_preset:
            for idx, path in enumerate(self._preset_paths):
                if path.name == start_preset or str(path) == start_preset:
                    self._preset_index = idx
                    self._load_current_preset(smooth)
                    return
        if self._preset_paths:
            self._load_current_preset(smooth)
        else:
            self._bridge.load_preset('idle://', False)
            self._active_label = 'idle://'

    def _load_current_preset(self, smooth: bool) -> None:
        if self._bridge is None or not self._preset_paths:
            return
        if self._preset_load_tick == self._update_tick:
            # Reentrancy guard: something already loaded a preset this
            # exact tick -- two independent advance triggers (this
            # effect's own preset_duration timer, an external caller such
            # as auto-vj-01) landed in the same frame. Refuse the second
            # one rather than swap the preset out again before it ever got
            # a chance to run a single solid-color sample. Logged at
            # WARNING because this indicates an upstream coordination gap,
            # not routine behavior.
            log.warning(
                'ProjectM: refused a second preset load in the same tick '
                '(tick=%d) -- the previous preset had no chance to be '
                'solid-color-checked', self._update_tick,
            )
            return
        self._preset_load_tick = self._update_tick
        # Any load supersedes a deferred one (P2-23): an external caller
        # picking a preset mid-transition must not be overridden by the start
        # preset when the transition ends.
        self._start_preset_pending = False
        self._preview_load_due = None
        path = self._preset_paths[self._preset_index % len(self._preset_paths)]
        log.info('ProjectM loading preset [%d/%d]: %s', self._preset_index + 1, len(self._preset_paths), path.name)
        self._bridge.load_preset(str(path), smooth)
        self._active_label = path.stem
        self._preset_timer = 0.0
        self._solid_color_duration = 0.0
        self._solid_color_check_time = None
        # Consumed at the top of the next render(), where the draw FBO is
        # correctly bound — priming here (inside update()) would render into
        # whatever target the app happens to have bound at the time.
        self._prime_pending = int(self.config.get('preset_warmup_frames', 0))

    def _make_switch_failed_cb(self) -> _SwitchFailedCbType:
        """Return a ctypes callback that logs preset load failures."""
        def _on_failed(preset_filename: bytes, message: bytes, _user_data) -> None:
            name = preset_filename.decode('utf-8', errors='replace') if preset_filename else '?'
            msg  = message.decode('utf-8', errors='replace') if message else '?'
            short = Path(name).name
            self.failed_presets[name] = msg
            log.warning('ProjectM preset failed: %s — %s', short, msg)
        return _SwitchFailedCbType(_on_failed)

    def _make_switch_requested_cb(self) -> _SwitchRequestedCbType:
        """Return a ctypes callback that logs libprojectM-initiated preset advances."""
        def _on_requested(is_hard_cut: bool, _user_data) -> None:
            log.debug('ProjectM auto-advancing preset (hard_cut=%s)', is_hard_cut)
        return _SwitchRequestedCbType(_on_requested)

    def next_preset(self) -> str | None:
        if not self._preset_paths:
            return None
        self._preset_index = (self._preset_index + 1) % len(self._preset_paths)
        self._load_current_preset(bool(self.config.get('smooth_transition', True)))
        return self._active_label

    def prev_preset(self) -> str | None:
        if not self._preset_paths:
            return None
        self._preset_index = (self._preset_index - 1) % len(self._preset_paths)
        self._load_current_preset(bool(self.config.get('smooth_transition', True)))
        return self._active_label

    def random_preset(self) -> str | None:
        if not self._preset_paths:
            return None
        if len(self._preset_paths) > 1:
            current = self._preset_index
            while self._preset_index == current:
                self._preset_index = random.randrange(len(self._preset_paths))
        self._load_current_preset(bool(self.config.get('smooth_transition', True)))
        return self._active_label

    @property
    def preset_count(self) -> int:
        """Return the total number of loaded presets (0 when none are available)."""
        return len(self._preset_paths)

    @property
    def current_preset_index(self) -> int:
        """Return the index of the currently displayed preset."""
        return self._preset_index

    @property
    def current_preset_path(self) -> str:
        """Return the absolute path for the active preset, if one is loaded."""
        if not self._preset_paths:
            return ''
        return str(self._preset_paths[self._preset_index % len(self._preset_paths)].resolve())

    @property
    def current_position_label(self) -> str:
        """Return the HUD label used for projectM preset position display."""
        return 'PROJECTM'

    @property
    def current_position_text(self) -> str:
        """Return current preset index text for the shared HUD."""
        if not self._preset_paths:
            return '0/0'
        return f'{self._preset_index + 1}/{len(self._preset_paths)}'

    @property
    def current_index(self) -> int:
        """Return the current 1-based preset index for shared HUD consumers."""
        if not self._preset_paths:
            return 0
        return self._preset_index + 1

    @property
    def current_total(self) -> int:
        """Return the total enabled preset count for shared HUD consumers."""
        return len(self._preset_paths)

    def goto_preset(self, index: int) -> str | None:
        """Go to a specific preset by index (wraps with modulo).

        Returns the preset label, or ``None`` when no presets are loaded.
        """
        if not self._preset_paths:
            return None
        self._preset_index = int(index) % len(self._preset_paths)
        self._load_current_preset(bool(self.config.get('smooth_transition', True)))
        return self._active_label

    def goto_preset_path(self, preset_path: str) -> str | None:
        """Go to a specific enabled preset by absolute path string.

        While the preset manager is open the selection moves at once but the
        load is debounced (see ``_PREVIEW_SETTLE_S``); render() performs it.
        """
        target = str(Path(preset_path).resolve())
        for idx, path in enumerate(self._preset_paths):
            if str(path.resolve()) == target:
                self._preset_index = idx
                if self._manager_preview_active and self._bridge is not None:
                    self._preview_load_due = self._clock() + self._PREVIEW_SETTLE_S
                    self._active_label = path.stem
                    return self._active_label
                self._load_current_preset(bool(self.config.get('smooth_transition', True)))
                return self._active_label
        return None

    def _service_preview_load(self) -> None:
        """Load the manager's selection once it has settled (P2-23)."""
        due = self._preview_load_due
        if due is None or self._clock() < due:
            return
        # _load_current_preset() clears the deadline; one refused by its
        # same-tick guard stays armed and is retried next frame.
        self._load_current_preset(bool(self.config.get('smooth_transition', True)))

    #: Audit 2026-11-26 P2-20: the preset manager's permanent deletes and its
    #: bulk move take two presses.  The first arms (the caller shows
    #: ``destructive_prompt()``); the same action on the same target pressed
    #: again within ``CONFIRM_WINDOW_S`` seconds confirms.  Anything else
    #: (``cancel_destructive()``, another action or target, the window
    #: running out, closing the manager) disarms; a key auto-repeat never
    #: confirms.  Same arm-then-confirm shape as media-01's SURE? menu rows.
    CONFIRM_WINDOW_S = 3.0
    _CONFIRM_LABELS = {
        'hard-delete': 'HARD-DELETE',
        'delete-quarantined': 'DELETE FOR GOOD',
        'quarantine-category': 'QUARANTINE ALL IN',
    }
    _confirm_armed: tuple[str, str, float] | None = None

    def confirm_destructive(self, action: str, target: str, *, repeat: bool = False) -> bool:
        """Return True when this press confirms ``action`` on ``target``.

        ``action`` is a ``_CONFIRM_LABELS`` key; ``target`` names what it
        acts on (a preset path or a category).  ``repeat`` is the key
        event's auto-repeat flag: a repeat leaves the armed state alone, so
        holding the key can neither confirm nor re-arm.
        """
        if repeat:
            return False
        now = self._clock()
        armed = self._confirm_armed
        if armed is not None and armed[:2] == (action, target) and now - armed[2] <= self.CONFIRM_WINDOW_S:
            self._confirm_armed = None
            return True
        self._confirm_armed = (action, target, now)
        return False

    def cancel_destructive(self) -> None:
        """Disarm a pending confirmation (any other key in the manager)."""
        self._confirm_armed = None

    def destructive_prompt(self) -> str | None:
        """The SURE? line for the armed action, or None when nothing is armed."""
        armed = self._confirm_armed
        if armed is None or self._clock() - armed[2] > self.CONFIRM_WINDOW_S:
            return None
        action, target = armed[0], armed[1]
        label = self._CONFIRM_LABELS.get(action, action.upper())
        name = Path(target).stem if action != 'quarantine-category' else target
        return f'SURE? {label} {name} -- press again to confirm'

    def set_manager_preview_active(self, active: bool) -> None:
        """Toggle manager preview mode to pause automatic preset mutation.

        Closing the manager loads a still-debounced selection at once, so a
        revert or a final pick is never left waiting.
        """
        if not active and self._preview_load_due is not None:
            self._load_current_preset(bool(self.config.get('smooth_transition', True)))
        self._confirm_armed = None
        self._manager_preview_active = bool(active)
        if self._manager_preview_active:
            self._preset_timer = 0.0
            self._solid_color_duration = 0.0
            self._solid_color_check_time = None

    def update(self, dt: float, audio: AudioData) -> None:
        super().update(dt, audio)
        # See _load_current_preset()'s reentrancy guard: this increments
        # once per frame so a load from update()'s own auto-advance and a
        # load from render()'s solid-color exclusion (or an external
        # caller reaching in the same frame) share one tick number.
        self._update_tick += 1
        self._install_pending_catalog()
        self._bass = float(audio.bass)
        self._mid = float(audio.mid)
        self._treble = float(audio.treble)
        if self._bridge_guest and self._bridge is None and _live_bridge_owner() is None:
            # The on-air instance this one deferred to is gone (P2-25).
            self._claim_bridge()
        if self._bridge is not None:
            if _live_bridge_owner() is None:
                # The owner was destroyed while this instance still draws
                # (a replaced pending scene); keep a thumbnail from claiming
                # the engine out from under it.
                global _bridge_owner
                _bridge_owner = weakref.ref(self)
            fps_hint = int(self.config.get('fps_hint', 60)) if dt <= 0.0 else int(max(1.0, min(240.0, round(1.0 / dt))))
            self._bridge.set_timing(self.time, fps_hint)
            self._bridge.add_pcm(audio.waveform)
            self._bridge.configure(
                self.width,
                self.height,
                fps_hint,
                float(self.parameters['beat_sensitivity']),
                float(self.parameters['preset_duration']),
                bool(self.config.get('lock_preset', False)),
                bool(self.config.get('start_clean', False)),
                self._texture_dirs(),
            )
            if self._start_preset_pending and not self.transition_active:
                # Deferred from _init() (P2-23): the compile lands after the
                # crossfade, not on frames that already render two effects.
                self._start_preset_pending = False
                self._load_start_preset()

            if not self._manager_preview_active:
                self._preset_timer += dt * max(0.1, float(self.parameters['speed']))
            if (
                not self._manager_preview_active
                and not bool(self.config.get('lock_preset', False))
                and self._preset_paths
            ):
                if self._preset_timer >= max(2.0, float(self.parameters['preset_duration'])):
                    # Hold the advance while a scene crossfade is running.
                    # projectm_load_preset_file compiles the preset's shaders
                    # synchronously on the render thread, and during a blend
                    # two effects are already rendering every frame — landing
                    # a compile there is what turns a transition into a
                    # visible hitch.  The timer keeps accumulating, so the
                    # switch happens as soon as the blend finishes.
                    if not self.transition_active:
                        self.next_preset()
                # Solid-color tracking itself happens in render() (it needs
                # the just-drawn framebuffer) -- see _update_solid_color_tracking().

    def resize(self, width: int, height: int) -> None:
        super().resize(width, height)
        if self._bridge is not None:
            self._bridge.set_window_size(width, height)

    #: Private render target projectM draws into: (framebuffer, colour
    #: texture, depth renderbuffer), sized ``self.width`` x ``self.height``.
    _pm_target: tuple | None = None

    def _private_target(self):
        """Return the private framebuffer for this frame, or None for the
        direct path (a library without the FBO entry point).

        Built on first use and rebuilt when the effect size changes, so the
        allocation never sits on a steady-state frame (audit P2-22).
        """
        if not bool(getattr(self._bridge, 'supports_offscreen', False)):
            return None
        size = (max(1, int(self.width)), max(1, int(self.height)))
        held = self._pm_target
        if held is not None and held[1].size == size:
            return held[0]
        self._release_private_target()
        tex = self.ctx.texture(size, 4)
        depth = self.ctx.depth_renderbuffer(size)
        fbo = self.ctx.framebuffer(color_attachments=[tex], depth_attachment=depth)
        self._pm_target = (fbo, tex, depth)
        return fbo

    def _release_private_target(self) -> None:
        """Free the private framebuffer and its attachments, if any."""
        held, self._pm_target = self._pm_target, None
        if held is not None:
            for obj in held:
                obj.release()

    def render(self) -> None:
        if self._bridge is not None:
            try:
                if self._preview_load_due is not None:
                    self._service_preview_load()
                target = self._private_target()
                if self._prime_pending > 0:
                    frames = self._prime_pending
                    self._prime_pending = 0
                    if target is None:
                        self._bridge.prime(frames, float(self.time), 1.0 / 60.0)
                    else:
                        self._bridge.prime(frames, float(self.time), 1.0 / 60.0, target.glo)
                if target is None:
                    self._bridge.render()
                else:
                    self._bridge.render_offscreen(target.glo, self.width, self.height)
                if (
                    not self._manager_preview_active
                    and not bool(self.config.get('lock_preset', False))
                    and self._preset_paths
                    and bool(self.config.get('solid_color_skip_enabled', False))
                ):
                    self._update_solid_color_tracking()
                return
            except Exception as exc:
                log.warning('ProjectM render failed; switching to fallback: %s', exc)
                self._bridge.destroy()
                global _shared_bridge
                if _shared_bridge is self._bridge:
                    _shared_bridge = None
                self._release_bridge_ownership()
                self._bridge = None
                self._active_label = 'projectM render error'

        self._fallback_prog['iTime'].value = self.time
        self._fallback_prog['iBass'].value = self._bass
        self._fallback_prog['iMid'].value = self._mid
        self._fallback_prog['iTreble'].value = self._treble
        self._fallback_vao.render(moderngl.TRIANGLE_STRIP)

    # Sample-block centres as fractions of the frame: middle plus four points
    # out toward the corners.  A single centre block only saw 0.48% of a 1080p
    # frame (0.12% at 4K), so presets that are lively at the edges and empty in
    # the middle read as flat.  Five smaller blocks cover the frame far better
    # for the same number of bytes read.
    _COLOR_SAMPLE_POINTS = ((0.50, 0.50), (0.25, 0.25), (0.75, 0.25),
                            (0.25, 0.75), (0.75, 0.75))
    _COLOR_SAMPLE_SIZE = 48
    # 2026-09-12 perf finding: five glReadPixels calls every render() frame
    # (60 fps) is a real per-frame cost. 10 Hz still resolves the default
    # 0.2s solid_color_duration threshold in ~2 samples -- coarser than
    # continuous monitoring, but the streak-reset logic in
    # _update_solid_color_tracking() only cares about real elapsed time
    # between samples, which this preserves exactly (it just samples that
    # timeline less often).
    _SOLID_COLOR_SAMPLE_INTERVAL_S = 0.1

    def _is_frame_solid_color(self) -> bool:
        """Return True when the current framebuffer samples as one flat color.

        Reads five 48×48 blocks spread across the frame via ``glReadPixels``
        and pools every sampled byte from all five together into one set —
        so a frame that's genuinely two-tone (half solid red, half solid
        blue) reads as high combined variance and is correctly not flagged,
        even though any individual block might look locally flat on its
        own. Called every render() frame while a preset is active (see
        ``_update_solid_color_tracking``), so this has to stay cheap: five
        small 48×48 reads into a preallocated buffer, not a full-frame
        readback, and no reallocation per call. Returns False (not solid)
        when the GL symbol cannot be loaded, so the detector degrades
        silently rather than skipping valid presets.
        """
        glrp = _get_glReadPixels()
        if glrp is None:
            return False
        size = self._COLOR_SAMPLE_SIZE
        buf = self._color_sample_buf
        view = np.frombuffer(buf, dtype=np.uint8)
        total = 0
        total_sq = 0
        n = 0
        for fx, fy in self._COLOR_SAMPLE_POINTS:
            px = int(self.width * fx) - size // 2
            py = int(self.height * fy) - size // 2
            px = max(0, min(px, max(0, self.width - size)))
            py = max(0, min(py, max(0, self.height - size)))
            try:
                glrp(px, py, size, size, _GL_RGB, _GL_UNSIGNED_BYTE, buf)
            except Exception as exc:
                log.debug('glReadPixels failed in solid-color detector: %s', exc)
                return False
            total += int(view.sum())
            total_sq += int(np.sum(view.astype(np.uint32) ** 2, dtype=np.uint64))
            n += view.size
        if n == 0:
            return False
        mean = total / n
        variance = max(0.0, total_sq / n - mean * mean)
        std = variance ** 0.5
        threshold = float(self.config.get('solid_color_std_threshold', _SOLID_COLOR_STD_THRESHOLD_DEFAULT))
        log.debug('Solid-color check: std=%.2f threshold=%.2f preset=%s',
                  std, threshold, self._active_label)
        return std < threshold

    def _update_solid_color_tracking(self) -> None:
        """Sample at up to ``_SOLID_COLOR_SAMPLE_INTERVAL_S`` (10 Hz) and
        track how long the screen has read as one flat color, excluding the
        preset once that streak crosses ``solid_color_duration``.

        Called every render() frame while active, but the actual
        glReadPixels sample is throttled to 10 Hz (2026-09-12 perf finding:
        five reads at full frame rate is a real per-frame cost). The streak
        still has to reset the instant a *sampled* frame isn't flat -- a
        once-per-interval snapshot can't distinguish "continuously flat for
        0.2s" from "flat for one sampled instant, twice" -- but that only
        requires continuous monitoring at the *sampling* rate, not the
        render rate: ``elapsed`` below is the real wall-clock gap between
        samples regardless of how many render() calls it spanned, so the
        streak math is unchanged by how often we choose to look. No warm-up
        grace period: a preset that opens on a flat color and takes its
        time waking up reads exactly as bad on a live stream as one that
        never recovers, so both are caught identically (raise
        ``preset_warmup_frames`` instead for a specific slow-building
        preset worth keeping).
        """
        now = time.monotonic()
        last = self._solid_color_check_time
        if last is not None and (now - last) < self._SOLID_COLOR_SAMPLE_INTERVAL_S:
            return  # not due for the next sample yet
        self._solid_color_check_time = now
        if last is None:
            return  # first sample since this preset loaded -- no elapsed baseline yet
        elapsed = max(0.0, now - last)
        if not self._is_frame_solid_color():
            self._solid_color_duration = 0.0
            return
        self._solid_color_duration += elapsed
        threshold = float(self.config.get('solid_color_duration', _SOLID_COLOR_DURATION_DEFAULT))
        if self._solid_color_duration < threshold:
            return
        excluded_path = self._preset_paths[self._preset_index % len(self._preset_paths)]
        log.warning('Solid-color preset auto-excluded: %s', excluded_path.name)
        self._save_excluded_preset_entry(excluded_path)
        self._drop_from_catalog_cache(excluded_path)
        self._preset_paths.pop(self._preset_index % len(self._preset_paths))
        if self._preset_paths:
            self._preset_index = self._preset_index % len(self._preset_paths)
            self._load_current_preset(False)
        else:
            log.warning('All presets excluded — no presets remain')

    @staticmethod
    def _dropin_root() -> Path:
        """Directory this drop-in lives in — the base for exclusion keys."""
        return Path(__file__).resolve().parent

    def _excluded_presets_file(self) -> Path:
        """Return path to the persistent auto-excluded-preset list."""
        return self._dropin_root() / 'excluded_presets.txt'

    @classmethod
    def _exclusion_key(cls, path: Path) -> str:
        """Relative POSIX key identifying a preset in the exclusion list.

        Keys are stored relative to the drop-in directory so the list keeps
        working when the repository is used from a different checkout.  The
        list used to hold absolute paths, which silently matched nothing in
        any clone but the one that wrote them — the whole list went dead and
        every already-known-excluded preset had to be re-detected the slow way.
        """
        resolved = path.resolve()
        try:
            return resolved.relative_to(cls._dropin_root()).as_posix()
        except ValueError:
            return resolved.as_posix()

    @classmethod
    def _exclusion_key_for_abs(cls, abs_path: str, _root: str | None = None) -> str:
        """``_exclusion_key`` for an already-resolved path.

        The catalog build has the resolved path in hand from the cached file
        scan, so going back through ``Path.resolve()`` would re-issue one
        syscall per preset -- thousands of them on every rebuild, for an
        answer that cannot have changed. ``_root`` lets a hot loop (e.g.
        ``_build_preset_catalog()``) pass ``_dropin_root().as_posix()``
        computed once for the whole pass instead of paying that syscall
        again on every single call.
        """
        root = _root if _root is not None else cls._dropin_root().as_posix()
        text = abs_path.replace('\\', '/')
        if text.startswith(f'{root}/'):
            return text[len(root) + 1:]
        return text

    @classmethod
    def _exclusion_key_from_line(cls, line: str) -> str:
        """Normalize one stored line into a relative key.

        Accepts legacy absolute entries and rebases them onto this drop-in
        when they carry the drop-in marker, so an accumulated list survives
        the migration instead of being discarded.
        """
        text = line.strip().replace('\\', '/')
        if not text:
            return ''
        if not text.startswith('/'):
            return text.lstrip('./')
        idx = text.find(_EXCLUSION_PATH_MARKER)
        if idx >= 0:
            return text[idx + len(_EXCLUSION_PATH_MARKER):]
        return text

    def _load_excluded_presets(self) -> set[str]:
        """Load the exclusion list as relative keys, migrating the file if needed.

        Cached at the instance level (``_excluded_presets_cache``) and
        returned as a fresh copy each call so callers remain free to mutate
        their own copy (see ``_remove_excluded_preset_entry``) without
        corrupting the cache. This file can run to thousands of lines, and
        ``preset_catalog()`` (which calls this) runs on every ProjectM
        manager keypress, not just when the exclusion list actually
        changes -- reading + re-parsing it that often measured as most of
        ``preset_catalog()``'s per-call cost. Invalidated by
        ``_save_excluded_preset_entry`` / ``_remove_excluded_preset_entry``,
        the only two places this instance ever writes the file.

        Rewrites the file in relative form (de-duplicated) the first time it
        encounters legacy absolute entries, so the migration happens once.
        """
        if self._excluded_presets_cache is not None:
            return set(self._excluded_presets_cache)

        f = self._excluded_presets_file()
        if not f.exists():
            self._excluded_presets_cache = set()
            return set()
        try:
            raw = f.read_text(encoding='utf-8').splitlines()
        except OSError as exc:
            log.warning('Could not read excluded_presets.txt: %s', exc)
            return set()

        keys: list[str] = []
        seen: set[str] = set()
        changed = False
        for line in raw:
            stripped = line.strip()
            if not stripped:
                changed = True
                continue
            key = self._exclusion_key_from_line(stripped)
            if not key:
                changed = True
                continue
            if key != stripped:
                changed = True
            if key in seen:
                changed = True          # duplicate from a pre-fix re-detection
                continue
            seen.add(key)
            keys.append(key)

        if changed:
            try:
                f.write_text('\n'.join(keys) + '\n', encoding='utf-8')
                log.info('ProjectM exclusion list migrated to relative paths '
                         '(%d entries, %d line(s) normalized/de-duplicated)',
                         len(keys), len(raw) - len(keys))
            except OSError as exc:
                log.warning('Could not migrate excluded_presets.txt: %s', exc)
        self._excluded_presets_cache = set(seen)
        return seen

    def _save_excluded_preset_entry(self, path: Path) -> None:
        """Append a single preset to the persistent exclusion file."""
        f = self._excluded_presets_file()
        try:
            with f.open('a', encoding='utf-8') as fh:
                fh.write(self._exclusion_key(path) + '\n')
        except OSError as exc:
            log.warning('Could not write excluded_presets.txt: %s', exc)
            return
        self._excluded_presets_cache = None

    def _remove_excluded_preset_entry(self, key: str) -> None:
        """Remove one relative key from the persistent exclusion file.

        Used when a preset graduates from "excluded" to "quarantined" --
        the file physically moves out of presets/, so leaving its old
        exclusion-list entry behind would make it linger in the manager's
        Excluded section pointing at a path that no longer holds it.
        """
        keys = self._load_excluded_presets()
        if key not in keys:
            return
        keys.discard(key)
        f = self._excluded_presets_file()
        try:
            f.write_text(('\n'.join(sorted(keys)) + '\n') if keys else '', encoding='utf-8')
        except OSError as exc:
            log.warning('Could not rewrite excluded_presets.txt: %s', exc)
            return
        self._excluded_presets_cache = None

    # -- Quarantine -------------------------------------------------------
    # A holding area between "auto-excluded" and "gone for good". Presets
    # move here from presets/ via the manager's Excluded category ('q'),
    # can be restored back to their exact original relative path ('r'), or
    # permanently deleted (Delete, confirmed by a second press -- no trash:
    # everything here was already reviewed once by definition).

    QUARANTINE_CATEGORY = '! Quarantined'
    EXCLUDED_CATEGORY = '! Excluded'
    DISABLED_CATEGORY = '! Disabled'

    def _quarantine_dir(self) -> Path:
        """Return path to the quarantine directory (sibling of presets/)."""
        return self._dropin_root() / 'quarantine'

    def _default_presets_root(self) -> Path:
        """Return this drop-in's own bundled presets/ directory.

        Quarantine only supports presets living under this root (see
        ``_relative_to_presets_root``): preserving "quarantine/x/y.milk
        mirrors presets/x/y.milk" for a preset living under an externally
        configured ``preset_dir``/``preset_dirs`` root would need
        remembering which root each file came from to restore it
        correctly, and nothing in this project's actual config uses one.
        """
        return self._dropin_root() / 'presets'

    def _relative_to_presets_root(self, abs_path: Path) -> Path | None:
        """Return ``abs_path``'s subpath under presets/, or None if it isn't there."""
        try:
            return abs_path.resolve().relative_to(self._default_presets_root().resolve())
        except (ValueError, OSError):
            return None

    def _scan_quarantine_files(self) -> list[Path]:
        """Return every preset file currently sitting in quarantine/."""
        root = self._quarantine_dir()
        if not root.is_dir():
            return []
        return sorted(p for p in root.rglob('*') if p.suffix.lower() in {'.milk', '.prjm'})

    def quarantine_preset(self, path_str: str) -> bool:
        """Move an excluded preset from presets/ into quarantine/, preserving
        its relative path, and drop its now-stale excluded_presets.txt entry.

        Reuses ``_deleted_presets`` (the same set delete_presets() uses) to
        mark the original path gone -- the cached filesystem walk
        (``_scan_preset_files``) still lists it at its old location until
        the next full rescan, and that's exactly the mechanism that already
        stops a stale scan entry from resurrecting a moved-away preset.
        """
        return self._quarantine_one(path_str) is not None

    def _quarantine_one(self, path_str: str) -> dict[str, object] | None:
        """``quarantine_preset()``'s move; returns it as a snapshot move
        entry (see ``_write_state_snapshot``) or None when nothing moved."""
        source = Path(path_str)
        rel = self._relative_to_presets_root(source)
        if rel is None or not source.is_file():
            log.warning('ProjectM: cannot quarantine (not under presets/): %s', path_str)
            return None
        source_key = str(source.resolve())
        dest = self._quarantine_dir() / rel
        exclusion_key = self._exclusion_key(source)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(dest))
        except OSError as exc:
            log.warning('ProjectM: quarantine move failed for %s: %s', path_str, exc)
            return None
        excluded = exclusion_key in self._load_excluded_presets()
        self._remove_excluded_preset_entry(exclusion_key)
        self._deleted_presets.add(source_key)
        # Same cleanup delete_presets() does on physical removal -- a
        # disabled preset that gets quarantined would otherwise leave a
        # permanently-stale, ever-growing entry in _disabled_presets (the
        # file is gone; disabled-ness no longer means anything for it).
        self._disabled_presets.discard(source_key)
        self._save_preset_state()
        log.info('ProjectM preset quarantined: %s', rel.as_posix())
        return {'from': str(source), 'to': str(dest), 'excluded': excluded}

    def quarantine_category(self, category: str) -> int:
        """Quarantine every preset currently shown under ``category``.

        Restricted to the Excluded/Disabled virtual categories -- this
        exists to clear a backlog of already-flagged presets in one go
        (Shift+Q), not to bulk-quarantine arbitrary real content. Reuses
        preset_catalog()'s existing category derivation as the single
        source of truth for "what's in this category" rather than
        re-deriving it, so this always matches what's on screen.

        Unlike quarantine_preset() (deliberately rescan-free -- see its
        own docstring -- since it's called one at a time, potentially
        often), a Disabled-category sweep quarantines items that are
        still sitting in self._preset_catalog (Excluded ones never are:
        _build_preset_catalog() skips them during the scan). Left alone,
        those entries would keep showing -- as both a real category row
        and a Disabled row -- pointing at files that no longer exist,
        until whatever next happened to trigger a refresh. Same
        refresh_preset_catalog() call delete_presets() already makes
        after its own batch; cheap here too since it reuses the cached
        file scan rather than re-walking disk.
        """
        if category not in (self.EXCLUDED_CATEGORY, self.DISABLED_CATEGORY):
            return 0
        paths = [
            entry['path']
            for entry in self.preset_catalog()
            if entry['category_key'] == category
        ]
        before = (set(self._disabled_presets), set(self._deleted_presets))
        moves = [m for m in (self._quarantine_one(path) for path in paths) if m is not None]
        count = len(moves)
        if count > 0:
            # Undoable: Ctrl+Z moves these files back (audit 2026-11-26 P2-20).
            self._snapshot_bulk_state('quarantine-category', moves, before)
        # Only Disabled leaves stale self._preset_catalog entries behind
        # (see docstring); Excluded is synthesized fresh from
        # _load_excluded_presets() on every preset_catalog() call, so a
        # refresh here would just repeat work for no visible effect.
        if count > 0 and category == self.DISABLED_CATEGORY:
            self.refresh_preset_catalog()
        # quarantine_preset() already logs each move individually; this
        # summary line is what makes the bulk action itself findable in
        # the log (Shift+Q on a large category is a lot of per-item lines).
        log.info('ProjectM Shift+Q: quarantined %d preset(s) from %s', count, category)
        return count

    def restore_from_quarantine(self, path_str: str) -> bool:
        """Move a quarantined preset back to its original path under presets/."""
        source = Path(path_str)
        try:
            rel = source.resolve().relative_to(self._quarantine_dir().resolve())
        except (ValueError, OSError):
            log.warning('ProjectM: cannot restore (not under quarantine/): %s', path_str)
            return False
        dest = self._default_presets_root() / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(dest))
        except OSError as exc:
            log.warning('ProjectM: restore move failed for %s: %s', path_str, exc)
            return False
        self._deleted_presets.discard(str(dest.resolve()))
        self._save_preset_state()
        # Unlike quarantine/delete, restoring genuinely needs a fresh walk:
        # the cached scan has no record of a file at this path at all.
        self.rescan_preset_files()
        self.refresh_preset_catalog(background=True)
        log.info('ProjectM preset restored from quarantine: %s', rel.as_posix())
        return True

    def delete_quarantined_preset(self, path_str: str) -> bool:
        """Permanently delete a quarantined preset.

        No trash: everything in quarantine/ was already reviewed once by
        definition (it only ever arrives there via 'q' on an
        already-auto-excluded preset).  The key handler confirms first
        (``confirm_destructive``).
        """
        target = Path(path_str)
        try:
            target.resolve().relative_to(self._quarantine_dir().resolve())
        except (ValueError, OSError):
            log.warning('ProjectM: refused to delete (not under quarantine/): %s', path_str)
            return False
        try:
            target.unlink()
        except OSError as exc:
            log.warning('ProjectM: quarantine delete failed for %s: %s', path_str, exc)
            return False
        log.info('ProjectM quarantined preset permanently deleted: %s', target.name)
        return True

    @staticmethod
    def _drop_from_catalog_cache(path: Path) -> None:
        """Remove a preset from the process-wide catalog cache.

        ``_init`` rebuilds ``_preset_paths`` from ``_catalog_cache`` on every
        effect switch, so without this a preset excluded at runtime comes
        straight back the next time ProjectM is activated — costing another
        ``solid_color_duration`` of a flat screen and appending another
        duplicate line — because the detector only popped the instance-local
        list.
        """
        global _catalog_cache
        with _catalog_lock:
            if _catalog_cache is None:
                return
            target = path.resolve()
            _catalog_cache = [it for it in _catalog_cache if it.path.resolve() != target]

    def _release_bridge_ownership(self) -> None:
        """Stop counting as the bridge's owner, if this instance is it."""
        global _bridge_owner
        if _live_bridge_owner() is self:
            _bridge_owner = None

    def destroy(self) -> None:
        # Intentionally keep the shared bridge alive across effect switches to
        # avoid costly projectM re-initialization churn.
        self._release_bridge_ownership()
        self._bridge = None
        self._release_private_target()
        self._fallback_vao.release()
        self._fallback_vbo.release()
        self._fallback_prog.release()


# No exit-time teardown of the shared bridge (0.12.6, owner decision after the
# 2026-09-05 audit).  An exit hook used to call projectm_destroy() on a
# worker thread with a 1 s join.  By then the main GL context is already
# gone, so on that thread every GL call libprojectM made while freeing its
# textures/FBOs/shaders was a no-op at best and, on a driver mid-teardown,
# an abort at exit at worst -- for resources the OS reclaims the moment the
# process ends.  The runtime re-init path (ProjectMEffect re-creating the
# bridge on the main thread) is unaffected and still destroys properly.
