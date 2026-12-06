# projectm-01 Operations

Owner: Drop-in Maintainers
Status: active
Last updated: 2026-12-06

## Purpose

Runbook for operating ProjectM preset playback in Unicorn Viz.

## Startup Checklist

1. Ensure libprojectM shared library is installed or `projectm_library` is set.
2. Ensure preset paths contain `.milk` or `.prjm` files.
3. Start Unicorn Viz and switch to ProjectM effect.
4. Verify preset navigation works with the next/previous preset keys.

## Live Controls

The key bindings are documented in one place only: `HELP_ENTRIES` in
`projectm_effect.py`, shown in the app's `H` help overlay.  The preset
manager's own footer lists the keys that work inside it.

## Runtime Notes

- Effect falls back to internal shader if native projectM load fails.
- Preset switching cadence depends on `preset_duration` and manual control.
- Disabled presets remain visible in the manager with an `OFF` status flag.
- Soft deletes quarantine files under `drop-ins/projectm-01/preset-trash/`.
- Permanent deletes and the bulk quarantine take two presses; undo after a
  bulk quarantine moves the files back, or refuses (changing nothing) when one
  cannot go back, e.g. a new file now sits at its old path.

## Related Docs

- ../README.md
- configuration.md
- integration.md
- troubleshooting.md
