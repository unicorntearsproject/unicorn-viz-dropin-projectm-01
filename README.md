# projectm-01 — ProjectM Effect

**Version 0.12.15**


A Unicorn Viz drop-in that embeds libprojectM / MilkDrop-style presets inside
the Unicorn Viz playlist and transition pipeline.

## Phase 1 Scope

- Load libprojectM via `ctypes`
- Scan preset directories for `.milk` / `.prjm`
- Build a preset catalog with inferred category paths from folder layout
- Support manager-side preset state (`enabled` / `disabled` / deleted)
- Feed live PCM waveform data from Unicorn Viz into projectM
- Render projectM into the active Unicorn Viz framebuffer
- Support next / previous / random preset switching
- Fall back gracefully when libprojectM is unavailable

## Config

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

## Hotkeys

See `HELP_ENTRIES` in `projectm_effect.py`, shown in the app's `H` help
overlay; the preset manager's footer lists the keys that work inside it.

## Native Dependency

This drop-in expects a projectM 4 shared library to be installed separately.

Typical Linux library names searched:

- `libprojectM-4.so`
- `libprojectM.so`

You can also set an explicit path via `projectm_library`.

## Presets

Preset packs are distributed as individual git repositories. The drop-in keeps
them under `presets/`, one cloned repo per subdirectory, and recursively scans
that tree for preset files. The `presets/` directory is git-ignored on purpose:
packs are large and fetched on demand rather than committed here.

```
drop-ins/projectm-01/presets/
  presets-cream-of-the-crop/      # ~9,800 .milk presets
  presets-milkdrop-original/      # ~550 .milk presets
  presets-milkdrop-texture-pack/  # textures referenced by presets
```

### Fetching / updating packs

Use the bundled helper (clones the curated default set, updates any already
present — safe to re-run):

```bash
bash drop-ins/projectm-01/fetch_presets.sh
```

Add extra packs by URL (also cloned into `presets/`):

```bash
bash drop-ins/projectm-01/fetch_presets.sh https://github.com/some/other-pack.git
```

To make a pack part of the default set, add its URL to `DEFAULT_PACKS` near the
top of `fetch_presets.sh`. List the current default set with `--list`.

You can also just `git clone` any pack repo into `presets/` by hand — the
scanner picks it up automatically on next launch.

Supported preset extensions in Phase 1:

- `.milk`
- `.prjm`

### Textures

Many presets reference shared texture images. Point `texture_dirs` at the
texture pack's inner `textures/` folder so they resolve:

```toml
texture_dirs = "drop-ins/projectm-01/presets/presets-milkdrop-texture-pack/textures"
```

### Excluded / Quarantined / Disabled (manager categories)

Three additional categories appear in the preset manager (`Ctrl+M`) — each
only when it actually has something in it — visually set apart from real,
path-derived categories (a leading `!` and a distinct accent colour), but
reachable the same way: select them like any other category.

- **`! Excluded`** — every preset currently listed in
  `excluded_presets.txt` (auto-excluded by the solid-color detector, see
  above). These files are still sitting in `presets/`, just skipped by the
  scanner.
- **`! Quarantined`** — presets moved out of `presets/` into `quarantine/`
  (a sibling directory, git-ignored, mirroring the same relative path
  structure — `presets/x/y.milk` becomes `quarantine/x/y.milk`).
- **`! Disabled`** — every currently-disabled preset that's still on disk,
  gathered into one place instead of having to hunt through each real
  category. This is an additional view, not a move — a disabled preset
  still appears in its normal category too.

The full excluded → quarantined → gone workflow is entirely manual, one
preset at a time, from inside the manager: select a preset in `! Excluded`
and press `Q` to move it to `! Quarantined`; from there, `R` restores it to
its exact original path, or `Delete` removes it permanently — no trash, since
anything reaching quarantine was already reviewed once by definition, but
like `Shift+Delete` and `Shift+Q` it takes a second press after `SURE?`.
`Ctrl+Z` after a `Shift+Q` moves the files back to `presets/`. See `HELP_ENTRIES` in `projectm_effect.py` (surfaced in the
app's own `H` help overlay) for the exact key bindings — this file doesn't
duplicate them so they can't drift out of sync.

---

## Structured Docs

- docs/planning.md
- docs/operations.md
- docs/configuration.md
- docs/integration.md
- docs/troubleshooting.md

## Manager Backend Status

The projectM manager backend is implemented in `projectm_effect.py` and
currently provides:

- category inference from preset paths
- all/none/category enable-disable operations
- selected preset enable-disable operations
- single and bulk delete operations with a local trash folder

The modal browser UI and hotkey wiring for interactive browsing are tracked in
`docs/planning.md` and are intentionally staged separately.

## Changelog

- **0.12.15** — A preset state file whose `disabled_presets` or `deleted_presets` is not a list now logs a warning instead of being ignored silently (audit 2026-11-26 P3-43); the duplicate `_catalog_lock` definition is gone and the README and docs point to `HELP_ENTRIES` instead of keeping their own key lists (P3-49, P3-50).
- **0.12.14** — On a read-only install (rpm/deb, an all-users Windows install) disabled/deleted preset state and its undo snapshots are saved again, in the per-user state folder (`~/.local/state/unicorn-viz/runtime/projectm/` on Linux) (tools audit A-P2-13); the shipped state file is read in place until then, never copied. A writable install uses exactly the same paths as before.
- **0.12.13** — Destructive preset-manager keys get a two-press confirmation (audit 2026-11-26 P2-20): `Shift+Delete`, `Delete` in Quarantined and `Shift+Q` arm on the first press (`SURE? …`) and act on a second press within 3 s; auto-repeat, any other key or closing the manager disarms (the key wiring lives in core `unicornviz/hotkeys.py`).  `Ctrl+Z` after a `Shift+Q` now moves the files back to `presets/` (and restores their exclusion entries; `Ctrl+Y` moves them again), refusing without changing anything when a file cannot go back.  projectM renders into a private framebuffer at the effect's size and is blitted into the caller's viewport, so it fills the frame at `render.internal_scale < 1` and fits inside Candy Frame instead of being clipped (P2-22).
- **0.12.12** — Preset compiles move off the costly frames (audit 2026-11-26 P2-23): the start preset loads when the transition into projectM ends and blends in (the crossfade shows the preset last on screen), and in the preset manager a held Up/Down loads only the preset it stops on (0.15 s settle).  The effects-browser thumbnail no longer drives the on-air projectM engine: it showed a random preset on air and resized the engine twice a frame; it now draws the fallback shader while projectM is on air (P2-25).
- **0.12.11** — libprojectM no longer leaks GL state into the app: the GL state its render, preset loads and resizes change (framebuffers, viewport, scissor, enables, blend, program, VAO, textures and samplers on units 0-7) is saved before each call and restored after it (audit 2026-11-26 P2-22).  A preset whose file name is not valid UTF-8 loads instead of raising (P2-24).  Bulk enable/disable undo snapshots are written to the app's `runtime/projectm/states/` instead of the drop-in's own `states/` (now git-ignored; undo history from before the move is not carried over) (P2-21).
- **0.12.10** — projectM's preset clock no longer jumps when the speed changes (a 1 → 2 change halved it): the effect declares `SPEED_TIME_BIAS` / `SPEED_TIME_SCALE` 1 / 0 so core's `apply_speed` leaves `self.time` alone (audit 2026-11-26 P2-1).
- **0.12.9** — Bulk delete in the preset manager no longer follows symlinks. For a preset that is a symlink, Shift+Delete used to delete the real file it pointed at (anywhere on disk) and Delete moved that real file into `preset-trash/`; both now act on the link only.
- **0.12.8** — **`solid_color_skip_enabled` now defaults to `false`**
  (was `true`), opt-in instead of opt-out: the library is already clean
  of flat presets, so the per-frame `glReadPixels` cost (even throttled
  to 10 Hz as of 0.12.7) shouldn't be paid unless an operator explicitly
  sets `solid_color_skip_enabled = true` in `[effects.ProjectMEffect]`.
  Config already carried the explicit `false` from 0.12.7's rollout, so
  this changes nothing for a config that already has the key set --
  only a config with the key entirely absent.
- **0.12.7** — **Per-frame `configure()` was ~165ms/frame; now a no-op
  once nothing has changed.** `update()` calls `_ProjectMBridge.configure()`
  every frame, and it unconditionally re-issued all seven ctypes setters
  including `projectm_set_texture_search_paths` -- a static, process-lifetime
  value re-applied 30-60x/second. `configure()` now diffs each parameter
  against the last-applied value and only calls the matching
  `projectm_set_*` setter when it actually changed, so a steady-state frame
  (only `fps_hint`, derived from live `dt`, ever really moves) skips the
  expensive texture-path rebuild entirely after the first call. Expected:
  ~165ms -> ~45ms/frame.
  **Solid-color check now samples at 10 Hz instead of every render() frame**
  -- five `glReadPixels` calls at 60fps was a second real per-frame cost.
  The streak-reset logic already tracked real elapsed wall-clock time
  between samples rather than assuming one frame = one sample, so
  throttling the *sampling* rate doesn't change what the detector can catch,
  just how often it looks. `[effects.ProjectMEffect] solid_color_skip_enabled`
  can still turn the whole check off, same as before.
  **Also**: temporary diagnostic logging around the prescan/warm_up boot
  path (`call_start`/`lock_wait`/`state_load`/`scan` timings), added while
  chasing a boot-time regression report -- safe to leave in, or strip once
  that's resolved.
- **0.12.6** — **No exit-time `projectm_destroy()`.** The exit hook ran it
  on a worker thread after the main GL context was already gone: GL calls
  off their context are no-ops at best and, on a driver mid-teardown, an
  abort at exit at worst — for resources the OS reclaims anyway. Removed
  (owner decision, 2026-09-05 audit O3). Runtime re-init still destroys
  the bridge properly on the main thread.
- **0.12.5** — **Startup catalog prewarm works again.** The throwaway stub
  that builds the preset catalog before the splash never set
  `_excluded_presets_cache`, which `_init()` adds; the exclusion-list
  loader raised on it, both `prescan` and `warm_up` logged "catalog build
  failed", and the first ProjectM activation paid the full preset-tree walk
  on the main thread mid-transition. One attribute on the stub, plus a test
  that builds the catalog through the stub path.
- **0.12.4** — Adds INFO-level logging for every user-triggered preset
  manager action that didn't already have it: `delete_presets()`
  (Delete/Shift+Delete — previously had zero success logging, only a
  failure warning), `quarantine_category()` (Shift+Q — a bulk summary
  line on top of the per-item lines `quarantine_preset()` already logs),
  `enable_all_presets()`/`disable_all_presets()` (Ctrl+A/Ctrl+Shift+A),
  `set_presets_enabled()` (E/D on a single preset),
  `enable_category()`/`disable_category()` (E/D on a category tab),
  `isolate_category()` (I), and `undo_last_bulk_state_change()`/
  `redo_last_bulk_state_change()` (Ctrl+Z/Ctrl+Y — previously silent
  either way). `quarantine_preset()`, `restore_from_quarantine()`, and
  `delete_quarantined_preset()` already logged and were left as-is.

- **0.12.3** — Adds a "quarantine all" bulk action (`Shift+Q`, categories
  pane, on the Excluded or Disabled tab) so a backlog of already-flagged
  presets can be cleared in one press instead of one at a time. New
  `quarantine_category()` reuses `preset_catalog()`'s existing category
  derivation as the source of truth for "what's in this category", so it
  always matches what's on screen, and is restricted to Excluded/Disabled
  only — this is for clearing a backlog, not bulk-quarantining arbitrary
  real content.

  Disabled presets (unlike Excluded ones, which `_build_preset_catalog()`
  already skips during the scan and so never enter `_preset_catalog` at
  all) are still sitting in `_preset_catalog` right up until they're
  quarantined — left alone, a rebuild wouldn't run and the just-quarantined
  entries would keep showing (both under their real category and under
  Disabled) pointing at files that no longer exist. Handled the same way
  `delete_presets()` already handles its own batch: one
  `refresh_preset_catalog()` call after the loop, which is cheap since it
  reuses the cached file scan rather than re-walking disk. Excluded skips
  that call entirely — nothing in `_preset_catalog` needs to change for it.

  Also fixes a smaller pre-existing gap surfaced while adding this:
  `quarantine_preset()` (the single-item `Q` action) never discarded the
  quarantined path from `_disabled_presets`, so quarantining a disabled
  preset one at a time left a permanently-stale, ever-growing entry
  behind — same cleanup `delete_presets()` already does on physical
  removal, now added here too.

- **0.12.2** — Fixes a crash-on-first-load bug in 0.12.1 itself, live-caught
  in a real session within hours of shipping: `_excluded_presets_cache` was
  initialised near the *end* of `_init()`, but the cold-catalog branch
  (no `warm_up()` having run yet — exactly the case on a session's first
  switch into ProjectM) calls `refresh_preset_catalog()` →
  `_build_preset_catalog()` → `_load_excluded_presets()` earlier in
  `_init()` than that, which reads the attribute before it exists:
  `AttributeError: 'ProjectMEffect' object has no attribute
  '_excluded_presets_cache'`. Two crashes in a row is enough to trip the
  core app's (unrelated, pre-existing) session crash-quarantine, which
  blocklists the *entire effect class* for the rest of the session — the
  visible symptom was every playlist advance logging "Effect
  ProjectMEffect is quarantined" and skipping straight past it, with
  nothing actually quarantined in the new preset-manager sense. Fixed by
  moving the cache initialization earlier in `_init()`, before the
  `refresh_preset_catalog()` call. New regression test
  (`test_init_does_not_crash_on_a_cold_catalog`) goes through the real
  `ProjectMEffect(ctx, w, h, config)` constructor against a headless GL
  context instead of the stub helper the rest of this file uses — the
  stub bypasses `_init()` entirely and pre-sets the attribute itself, so
  it structurally cannot catch an ordering bug *inside* `_init()`;
  confirmed it reproduces the exact production traceback against the
  0.12.1 code and passes against this fix.

- **0.12.1** — Fixes a real performance regression introduced by 0.12.0,
  caught by profiling before it shipped further: `preset_catalog()` (which
  runs on **every** ProjectM-manager keypress, not just when something
  changes — `_sync_projectm_manager()` calls it unconditionally at the top
  of the key handler) measured **166ms per call** against this owner's
  ~9,800-preset library with a ~7,700-entry exclusion list — a very
  noticeable stall on every single Up/Down navigation keypress.

  Root cause: `_dropin_root()` calls `Path(__file__).resolve()`, a real
  filesystem syscall, and the Excluded-section loop called it once *per
  excluded entry* (7,676 redundant syscalls for a value that never
  changes within one call). Fixed by hoisting it out of the loop, and
  while in there, found and fixed the identical bug in the actual
  catalog-rebuild hot loop (`_build_preset_catalog()`'s call to
  `_exclusion_key_for_abs()`, pre-existing, not introduced by 0.12.0) —
  `_exclusion_key_for_abs()` now accepts an optional pre-computed root so
  a hot loop only pays the syscall once per pass instead of once per
  preset (measured ~159ms for a ~10,000-preset library). Also added an
  instance-level cache for `_load_excluded_presets()` (invalidated by the
  two methods that write the file) so the multi-thousand-line file isn't
  re-read and re-parsed on every keypress either, and switched the
  Excluded-section entry builder from `Path` construction to plain string
  ops (building ~7,700 `Path` objects per call was itself a meaningful
  chunk of the remaining cost). End-to-end: 166ms → ~19–40ms per call.

  Along the way, fixed a latent cross-platform bug in the new string-based
  entry builder before it ever shipped: naively concatenating
  `str(dropin_root)` with the (always forward-slash) exclusion key would
  have produced a mixed-separator path string on Windows. Uses
  `.as_posix()` for the root instead, so the whole path stays
  forward-slash and re-parses correctly on any platform.

  6 new regression tests for the caching behavior and the stale-scan-cache
  interaction specifically (quarantining a preset must not let a cached
  filesystem-scan entry resurrect it, without needing a full rescan to
  stay correct — verified directly, not just by inspection this time).

- **0.12.0** — Preset manager gains three special categories (only shown
  when non-empty): `! Excluded` (everything in `excluded_presets.txt`),
  `! Quarantined` (presets moved out of `presets/` into a new `quarantine/`
  sibling directory, preserving relative path structure), and `! Disabled`
  (every disabled-but-present preset, gathered into one view). New actions:
  `Q` moves a selected Excluded preset to quarantine and drops its stale
  exclusion-list entry; `R` restores a Quarantined preset to its exact
  original path; `Delete` on a Quarantined preset permanently deletes it —
  no trash, no confirmation, since anything there was already reviewed
  once by definition. `E`/`D` (enable/disable) are suppressed on Excluded/
  Quarantined entries, which aren't part of the normal rotation.

  New methods: `quarantine_preset()`, `restore_from_quarantine()`,
  `delete_quarantined_preset()`, `_remove_excluded_preset_entry()`.
  Quarantine reuses `_deleted_presets` (the same set `delete_presets()`
  uses) to stop a stale cached filesystem-scan entry from resurrecting a
  moved-away preset, the same mechanism the soft-delete trash already
  relied on — no new bookkeeping concept, no expensive full rescan except
  on restore (where one's actually needed, since the cache has no record
  of a file at that path at all).

  `preset_catalog()` now appends synthetic entries for the three sections;
  `unicornviz/catalog_browser.py` (the shared model behind both this
  manager and the effects browser) gained a small, generically useful
  `HIDDEN_FROM_ALL_PREFIX` convention (categories starting with `!` are
  reachable by selecting them directly but excluded from the `(all)`
  catch-all view and its counts) so the new categories don't inflate or
  duplicate into the "(all)" tally — reused, not projectM-specific.

  32 new regression tests across
  `drop-ins/projectm-01/tests/test_quarantine.py` (real filesystem moves
  against a tmp_path tree — 16 tests),
  `tests/test_catalog_browser.py` (5 new tests for the hidden-from-all
  convention), and `tests/test_hotkeys_projectm_manager.py` (6 new tests
  for the Q/R/Delete key routing). Caught and fixed a real bug before
  shipping: an early version of the Disabled-section builder appended to
  the same list it was iterating, re-visiting (and infinitely
  re-duplicating) each newly appended copy since those are disabled too.

- **0.11.0** — Replaces the dark-only, once-per-interval check with a
  continuous **solid-color** detector: any frame that reads as
  functionally one flat color — any color, not just black — counts
  toward a running streak, and the preset is permanently excluded once
  that streak crosses `solid_color_duration` (default 0.2s). The streak
  resets to zero the instant a frame isn't flat, so a preset that goes
  solid black, recovers, then goes solid blue two seconds later still
  gets caught on either span independently — they don't need to match or
  connect. No warm-up grace period: a preset that opens on a flat color
  and takes its time waking up reads exactly as bad on a live stream as
  one that never recovers, so both are caught identically.

  What actually distinguishes "solid" from "lively" is variance, not
  brightness — a solid magenta or solid white frame has *high* average
  brightness, so the old mean-brightness check could never have caught
  it. The five 48×48 sample blocks (unchanged) are now pooled into one
  combined set and their standard deviation compared against
  `solid_color_std_threshold` (default 4.0, out of 255) — pooling across
  all five, not per-block, means a frame that's genuinely two-tone (half
  solid red, half solid blue) still reads as high-variance and is
  correctly not flagged, even though each individual block might look
  locally flat on its own.

  Runs every render() frame while active (previously gated to roughly
  once per `dark_skip_after`) — this genuinely needs continuous
  monitoring; a once-per-interval snapshot can't distinguish
  "continuously flat for 0.2s" from "flat for one sampled instant,
  twice." The glReadPixels buffer is now preallocated once and reused
  every frame rather than allocated fresh per check.

  Persistent exclusion list renamed `dark_excluded.txt` →
  `excluded_presets.txt` to match (the old file's ~7,400 hard-earned
  entries are now orphaned — a full-library re-sweep at a fast preset
  interval is the planned way to rebuild it against the new detector).
  Config renamed to match: `dark_skip_enabled` →
  `solid_color_skip_enabled`, `dark_skip_after` → `solid_color_duration`,
  `dark_brightness_threshold` → `solid_color_std_threshold`.

  Also adds a same-tick reentrancy guard in `_load_current_preset()`:
  refuses a second preset load within one frame, logged at WARNING. This
  is a defensive, contained fix for part of a confirmed-but-separate bug
  (a preset sometimes gets swapped out again in well under a second,
  with zero frames rendered in between — meaning no solid-color sample
  ever gets a chance to run for it regardless of tuning); the
  investigation traced the likely root cause to auto-vj-01's async
  `goto_effect()` leaving `projectm_active()` reading a stale reference
  during a crossfade, which is out of scope for this drop-in to fix on
  its own.

  9 regression tests for the new detector/streak-tracking/reentrancy
  guard (`tests/test_solid_color_check.py`, superseding
  `test_dark_check.py`); the main-repo's own
  `tests/test_projectm_dark_exclusion.py` renamed to
  `test_projectm_solid_color_exclusion.py` and updated to match.

- **0.10.4** — Fixes the dark-preset check degrading from "once per
  `dark_skip_after` interval" into "every single frame" for the rest of
  a preset's life. `update()` armed `_dark_check_needed` once
  `_dark_skip_timer` crossed `dark_skip_after`, but never reset the
  timer back to 0 — so the moment `render()` cleared the flag after
  consuming one check, the very next frame's `update()` saw the timer
  still pinned above threshold and re-armed it immediately. Confirmed
  live via a real session log at DEBUG level: one preset logged 307
  separate "Dark check" evaluations over its run instead of the
  intended handful. Also fixes `__init__.py`'s eager relative import
  (`from .projectm_effect import ProjectMEffect`), which broke pytest's
  module import of this drop-in's own test tree exactly the way
  webcam-01's `__init__.py` already documented and fixed for itself —
  this drop-in never got the same fix, so it had no test suite at all
  until now. First test suite for this drop-in: 6 regression tests for
  the timer-arm/reset/re-arm sequence.

  **Not yet fixed, still under investigation:** a second, separately
  confirmed mechanism where a preset gets swapped out again within well
  under a second of loading — sometimes with a second "ProjectM loading
  preset" line appearing in the very next log line, zero frames
  rendered in between — meaning the dark check literally never gets a
  chance to run for that preset at all, regardless of `dark_skip_after`.
  Five such zero-check loads found in one session log. Root cause looks
  like a race between this drop-in's own `preset_duration` auto-advance
  and an external caller (very likely auto-vj-01) forcing a preset
  change in the same frame; needs auto-vj-01-side investigation to
  confirm.

- **0.10.3** — trashing a preset no longer rebuilds the catalog on the render
  thread at all. The playback list is pruned in place so the advance to the
  next preset stays correct, and the full catalog rebuild runs on a
  `projectm-catalog` worker; the result is installed at the top of the next
  `update()`, never by the worker itself, so nothing swaps the catalog while
  update/render are walking it. Superseded rebuilds are dropped via a
  generation counter.

- **0.10.2** — stop rebuilding the preset catalog from disk on every state
  change. Disabling or trashing a preset from a hotkey re-walked all ~10,000
  preset files and called `Path.resolve()` on each one, synchronously inside
  event handling — measured as an **11-second full-app freeze** twice in one
  session on the owner's rig, under concurrent OBS record+stream disk load.
  Nothing on disk changes when a preset is disabled, so the walk is cached and
  the catalog is rebuilt by re-applying filters in memory; the resolved path
  from the cached scan is reused for the dark-exclusion key instead of
  re-resolving per file. Locally 0.82 s -> 0.27 s, and the disk walk is gone
  from the hotkey path entirely. `rescan_preset_files()` forces a fresh walk
  when the presets on disk really did change.

- **0.10.1** — hold the timer-driven preset advance while a scene crossfade
  is running. `projectm_load_preset_file` compiles the preset's shaders
  synchronously on the render thread, and during a blend the app is already
  rendering two effects every frame, so a compile landing there is what turns
  a transition into a visible hitch. The preset timer keeps accumulating, so
  the switch happens as soon as the blend finishes — at most a second or two
  later on a 20 s preset duration. Uses the new `BaseEffect.transition_active`
  flag (core 1.0.0-beta.55).

- **0.10.0** — dark-exclusion overhaul: the list was mostly not working, so
  presets already known to be black were replayed, each costing a fresh
  `dark_skip_after` of dead screen.

  - **Exclusion keys are now relative to this drop-in.** They were absolute
    paths, which silently matched nothing in any checkout but the one that
    wrote them — the whole accumulated list went dead when the repo was used
    from a second location, and every known-dark preset had to be re-earned
    one black screen at a time. Legacy absolute entries are rebased onto the
    local drop-in (from any clone) and de-duplicated on first read, so nothing
    already learned is thrown away.
  - **Runtime exclusions now evict from the process-wide catalog cache.**
    `_init` rebuilds the playable list from `_catalog_cache` on every effect
    switch, but the dark detector only popped the instance-local list — so
    everything excluded during a session came straight back on the next
    switch to ProjectM, replayed its black screen, and appended another
    duplicate line. (That was the source of the duplicate entries in the
    list.)
  - **`dark_skip_after` default cut from 3.0s to 0.2s.** This is a VJ
    backdrop, not a MilkDrop viewer; a multi-second warm-up reads as a dead
    screen, so slow-building presets are now retired quickly rather than
    tolerated.
  - **Wider dark sampling at the same cost.** The detector sampled a single
    100×100 block dead centre — 0.48% of a 1080p frame, 0.12% at 4K, so it
    got *more* trigger-happy the higher the resolution and mistook
    edge-active presets for black ones. It now averages five 48×48 blocks
    spread across the frame for ~the same bytes read. Still at most one check
    per preset, never per frame, and only while ProjectM is the active
    effect.
  - **Added `preset_warmup_frames`** (default 0, off): renders that many
    throwaway frames right after a preset loads, before the first visible
    frame. A preset's warm-up is its feedback texture filling in over
    rendered frames, not a time ramp — the effect already reports a large
    randomized frame time, so only actually running frames arrives pre-warmed.
    Raise it if slow-building presets you want to keep are being excluded.

- **0.9.0** — initial versioned release.
