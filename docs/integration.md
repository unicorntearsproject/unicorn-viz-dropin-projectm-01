# projectm-01 Integration

Owner: Drop-in Maintainers
Status: active
Last updated: 2026-12-06

## Purpose

Describe ProjectM drop-in integration with Unicorn Viz rendering/audio systems.

## Integration Points

- Implements a standard effect class in playlist flow.
- Feeds live waveform PCM to projectM bridge each frame.
- Renders into a private framebuffer at the effect's size (the size projectM
  is given), then blits it into the caller's framebuffer at the caller's
  viewport, scaling when they differ (audit 2026-11-26 P2-22): projectM
  draws at (0, 0) of its own size and ignores the viewport, so drawing
  straight into the app's target clipped it at `render.internal_scale < 1`
  and cropped it inside Candy Frame.  A library without
  `projectm_opengl_render_frame_fbo` keeps the direct path.  Participates in
  transitions like other effects.
- Preset loads compile shaders on the render thread, so they are kept off the
  costly frames: the start preset loads once the scene transition into the
  effect has ended (the crossfade shows the preset the engine last had up),
  and while the preset manager is open a selection change loads only after
  it has been still for 0.15 s (`_PREVIEW_SETTLE_S`); closing the manager
  loads a pending selection at once.
- One native projectM engine is shared by every instance.  An instance built
  at a different size while another one drives the engine (the effects
  browser thumbnail) draws the fallback shader and never touches the engine;
  it takes the engine over if the on-air instance is destroyed first.  A
  same-size successor (a projectM to projectM scene change) shares it.

## Dependency Boundary

- Native dependency: libprojectM (external runtime library).
- Graceful fallback shader ensures playlist stability when native layer is unavailable.

## Related Docs

- ../README.md
- operations.md
- configuration.md
- troubleshooting.md
