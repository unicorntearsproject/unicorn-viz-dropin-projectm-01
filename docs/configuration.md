# projectm-01 Configuration

Owner: Drop-in Maintainers
Status: active
Last updated: 2026-12-06

## Purpose

Reference for ProjectM effect runtime and preset-loading keys.

## Config Block

```toml
[effects.ProjectMEffect]
speed = 1.0
preset_duration = 20.0
smooth_transition = true
lock_preset = false
start_clean = false
beat_sensitivity = 1.0
fps_hint = 60
projectm_library = ""
preset_dir = ""
preset_dirs = "drop-ins/projectm-01/presets"
texture_dirs = ""
start_preset = ""
```

## Notes

- Use `projectm_library` for explicit shared-library path when autodiscovery fails.
- Use `preset_dir`/`preset_dirs` to point at external preset packs.
- Keep `fps_hint` aligned with show target for smoother motion.
- `start_preset` (or a random enabled preset when empty) loads when the
  transition into projectM has ended, blending in per `smooth_transition`.
- Preset manager state is persisted at `runtime/projectm/preset_manager_state.json`,
  with undo snapshots in `runtime/projectm/states/`.  When the app folder cannot
  be written (an rpm/deb or all-users Windows install) both go under the
  per-user state folder instead (`~/.local/state/unicorn-viz/` on Linux); the
  shipped `drop-ins/projectm-01/preset_manager_state.json` is then read in
  place until the first save, never copied.
- Non-permanent delete operations move presets into `drop-ins/projectm-01/preset-trash/`.

## Related Docs

- ../README.md
- operations.md
- integration.md
- troubleshooting.md
