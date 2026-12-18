# Aqura optimizations

Aqura is a fork of Zen Browser (Firefox/Gecko 162) that keeps every Zen
feature and its visual polish, and applies only optimizations that are safe
and measurable. Internal identifiers (`zen.*` prefs, `Zen*` classes, file
names inside omni.ja) are unchanged so upstream UI code keeps working;
only user-visible branding changed to Aqura.

## Build-time optimizations

- **-O3 for all release builds** (`configs/common/mozconfig`). Upstream PGO
  builds already forced `-O3` on Linux, but non-PGO builds stayed at `-O2`.
  Aqura requests `-O3` explicitly. Set `AQURA_MARCH=x86-64-v2`,
  `x86-64-v3`, or `native` for an optional micro-architecture tune.
- **Rust opt-level 3** (`RUSTC_OPT_LEVEL=3`, same file). Verified in the
  downloaded engine (`build/moz.configure/rust.configure`): Mozilla defaults
  Rust to opt-level 2 even with optimizations on, while C++ gets `-O3`.
  Stylo/WebRender are Rust, so this closes that gap at the cost of longer
  Rust compile times. (BOLT has no `--enable-bolt` option in Gecko 162, and
  jemalloc + Rust `codegen-units=1` are already on by default — checked in
  `engine/build/moz.configure/`, so they are not duplicated here.)
- **PGO + cross/full LTO** are kept from upstream
  (`configs/linux/mozconfig`, `ZEN_RELEASE`). The GitHub workflow in
  `.github/workflows/aqura-linux.yml` runs the same two-stage PGO build.
- A fresh MAR signing key is generated per CI run
  (`scripts/mar_sign.sh -g`) so Aqura never ships upstream Zen's embedded
  update-signing key. Auto-update is disabled by default anyway (below).

## Runtime preference defaults (`prefs/aqura/performance.yaml`)

All values are modest multiples of stock defaults and only take effect on
the workloads they target (upper bounds, not preallocation):

| Pref | Default | Aqura | Why |
| --- | --- | --- | --- |
| `gfx.content.skia-font-cache-size` | 5 MiB | 20 | text-heavy pages re-rasterize less |
| `gfx.canvas.accelerated.cache-size` | 256 MiB | 512 | fewer Canvas2D cache evictions |
| `image.mem.decode_bytes_at_a_time` | 16384 | 32768 | faster large-image decode |
| `image.cache.size` | 20 MiB | 40 MiB | decoded images stay cached longer |
| `content.notify.interval` | 120000 µs | 100000 | slightly snappier first paint |
| `browser.cache.memory.capacity` | auto | 65536 KiB | more hot images stay cached on 8 GB+ machines |
| `browser.cache.disk.preload_chunk_count` | 4 | 8 | reads ahead of the disk cache |
| `network.buffer.cache.size` / `.count` | 32768 / 24 | 65535 / 48 | larger network buffers |
| `network.http.max-connections` | 900 | 1800 | busy pages are not connection-starved |
| `network.http.max-persistent-connections-per-server` | 6 | 10 | more reuse per host |
| `network.http.max-urgent-start-excessive-connections-per-host` | 3 | 5 | urgent subresources start sooner |
| `network.http.request.max-start-delay` | 10 | 5 | less start-up queuing delay |
| `network.dnsCacheExpiration` | 60 s | 3600 s | fewer repeat DNS lookups |

Deliberately **not** included: GC tuning (fights Mozilla's defaults and
varies by workload), disabling network pacing, oversized media caches, and
`gfx.webrender.all` / forced-acceleration prefs that can regress or crash
on weaker GPUs. Zen already ships sessionstore saves every 60 s
(`prefs/firefox/browser.yaml`), smooth-scroll tuning, and disabled
telemetry/studies, so those are not duplicated.

## Fork-update prefs (`prefs/aqura/updates.yaml`)

Aqura has its own release cadence, so the updater must never fetch Zen
builds over an Aqura install: `app.update.auto`,
`app.update.background.scheduling.enabled`, and
`app.update.service.enabled` are off, and Zen's in-app "updated"
notification is off (`prefs/zen/updates.yaml`). Update by installing a new
Aqura build. (Re-enable updates only after hosting your own update server
and MAR signing key.)

## UI performance tweaks (`src/zen`)

No features, animations, or acrylic/blur effects were removed — only made
cheaper:

- Acrylic `backdrop-filter` radius 42px → 24px (compact-mode toolbar) and
  40px → 24px (URL bar). Fragment/compositing cost scales with radius;
  the frosted look is preserved.
- `ZenSpaceManager.onWindowResize` coalesces resize-event bursts into one
  pass per animation frame (direct startup calls still run immediately).
- `ZenLibrarySpacesSection` batches scroll-border metric reads into one
  `requestAnimationFrame` per burst instead of one per scroll event.

## Runnable build without compiling Gecko

`scripts/build-aqura-from-release.py` repackages an official Zen Linux
tarball into a runnable Aqura build: binary renamed to `aqura`,
`application.ini`/`platform.ini`/`updater.ini` rebranded, update URL pointed
at a dead `.invalid` host, Aqura icons and `brand.ftl` strings installed,
the CSS/JS tweaks above applied inside `browser/omni.ja` (repacked stored,
like Mozilla, so startup still memory-maps entries), Aqura prefs injected
both as autoconfig (`defaults/pref/aqura.js` + `aqura.cfg`) and into
`defaults/preferences/firefox.js`, then tarred as
`aqura.linux-x86_64.tar.xz` and optionally an AppImage.

```sh
python3 scripts/build-aqura-from-release.py \
  --source zen.linux-x86_64.tar.xz --out-dir dist --appimage
```

Note: `--version` still prints the compiled-in upstream string
(`Mozilla Zen 1.27b`) in repackaged builds; only a full source build
(`.github/workflows/aqura-linux.yml`) fixes that. Everything user-visible
in the UI shows Aqura branding.

## Full source build (CI)

`.github/workflows/aqura-linux.yml` is a standalone `workflow_dispatch`
workflow for Linux x86_64 (PGO optional, optional `AQURA_MARCH`, optional
runner label if you have a bigger/Blacksmith runner). It needs no Zen-org
secrets; API-key secrets are optional. Publishing to GitHub requires
creating the fork on GitHub first — the local clone alone cannot push or
run CI.
