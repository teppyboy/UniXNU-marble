# AGENTS.md

## Project

- **Name:** `UniXNU-marble` — iOS 27 port for Redmi Note 12 Turbo / POCO F5 (SM7475, Adreno 725).
- **Target:** iOS 27.3.1 (`24C101`) userspace, `24B119` XNU `12377.121.6`, branch `os27`.
- **Remotes:** `origin` (`teppyboy/UniXNU-marble`), `upstream` (`UniXNU/UniXNU-fuxi`, Xiaomi 13 reference).
- **Python venv:** `tools/marble-build/venv/bin/python` (Python 3.11+ with USB/build deps; run scripts with `PYTHONPATH=scripts` when importing sibling modules).

## Search & Slow-Directory Rules

- **Never** run recursive `grep -r`, `rg --no-ignore`, `find`, or `du` over `outputs/`, `inputs/`, `build/`, `.git/`, or bare `.` without excluding them.
  - `outputs/UniXNU_marble/inputs/data/` contains multi-gigabyte APFS disk images (`data.img` 64 GiB, `combined.img` 73 GiB).
  - `outputs/UniXNU_marble/build/` holds tens of gigabytes of kernel objects, worktrees, firmware, and logs.
  - Recursive scans peg CPU cores for 40+ minutes and stall workers.
- **Always** prefer `git grep` or `rg` (which respect `.gitignore`), or scope commands to tracked source directories: `package/`, `hal/`, `scripts/`, `patches/`, `profiles/`, `shared/`, `socs/`, `dts/`, `docs/`.
- **Known local XNU checkout** (do not search the disk for `xnu-work`):
  `outputs/UniXNU_marble/build/swarm-boot/kernel-path/final-ios17/inputs/sdk/tree/.cache/xnu-work`
- When inspecting a specific boot capture or log under `outputs/UniXNU_marble/build/first-boot/<run>/`, read that exact file (use `grep -a` on `kernel.log` since msgbuf captures can contain NUL bytes).

## Commands

Run from the repository/workspace root:

- **Build image (default, 7-core resident USB):** `./marble build`
- **Build image with Bluetooth:** `./marble build --bluetooth`
- **Launch development build:** `./marble`
- **View device logs:** `./marble debug`
- **Enter bootloader / temporary RAM boot:** `./marble bootloader` and `./marble boot`
- **Linux standalone XNU object check:** `bash scripts/build_xnu_objects.sh /tmp/marble-objects`
- **Component patch export** (after editing & staging files under `shared/sources/`):
  ```sh
  git add shared/sources/<component>/...
  tools/marble-build/venv/bin/python scripts/export_component_patches.py --write
  ```
- **Core host tests** (fast, run relevant subset for every change):
  ```sh
  PYTHONPATH=scripts tools/marble-build/venv/bin/python -m unittest \
    scripts/test_marble_sources.py \
    scripts/tests/test_appleauth.py \
    scripts/test_fairplay_pager.py \
    scripts/test_boot_bindfs_mounts.py \
    scripts/test_marble_wan.py \
    scripts/test_marble_nas.py \
    scripts/tests/test_apfs_seal.py
  ```
  Additional targeted checks live under `scripts/tests/check_*.py` (e.g., `check_marble_sensors.py`, `check_marble_cpu_dvfs_policy.py`, `check_marble_display_features.py`, `check_media_gnss_probes.py`, `check_roothide_policy.py`).

## Repository Layout

| Path | Purpose |
| --- | --- |
| `package/`, `hal/`, `dts/` | Board drivers, runtime policies, AudioServerPlugIn HAL, device tree |
| `shared/source/`, `shared/sources/` | Shared UniXNU sources and vendored component trees (hash-checked) |
| `patches/xnu-12377/`, `patches/components/` | XNU `12377.121.6` startup patch series and exported component diffs |
| `profiles/`, `board.toml` | Separate system version (`profiles/system.json`), kernel ABI (`profiles/os/kernel/profile.toml`), storage identity, and boot args |
| `scripts/`, `scripts/tests/` | Build, pack, overlay, signing, verification, and host test tooling |
| `outputs/UniXNU_marble/` | Local-only inputs, build trees, boot logs, and `development/marble.img` (ignored by Git; never scan recursively) |

## Working Rules & Boundaries

- **Commits:** Small, scoped, single-line English Conventional Commits (`feat(scope): ...`, `fix(scope): ...`, `test(scope): ...`). Split unrelated changes into separate commits.
- **Check before adding:** Inspect existing component directories and implementations before writing new code. Keep device changes in this repository and NativeMetal driver changes in the companion NativeMetal repository.
- **Separate configs:** System version and kernel ABI live in separate files (`profiles/system.json` vs `profiles/os/kernel/profile.toml`).
- **Component patches:** After editing `shared/sources/*`, stage the files and regenerate `patches/components/*.patch` via `scripts/export_component_patches.py --write`; verify with `scripts/test_marble_sources.py`.
- **Single-owner hardware/build lock:** Only one runner at a time may mutate `xnu-work`, `outputs/UniXNU_marble/development/marble.img`, `outputs/UniXNU_marble/build/runtime*`, or talk to the phone over USB/fastboot/OrangeFox/SSH. Parallel workers stay read-only or use isolated worktrees/disjoint files.
- **Device operations:** Follow the user's requested scope. Use `reboot-bootloader` after a successful RootStage2 handshake and `fastboot boot` for temporary booting. Keep a fresh output directory per boot capture. Do not overwrite persistent partitions (`boot_b`, `disk1s1`) without explicit authorization.
- **Unified image & single-boot verification:** When compatible subsystems fit within the 128 MiB `runtime.gpuaddon` cap and bootloader arg limit, merge them into one unified image (`development/marble.img`, e.g., `bluetooth=1`, `marble-roothide=1`, `appsync=1`, `marble-camera=1`) and verify everything in a single boot instead of splitting into separate per-feature builds/boots. Split only for mutually exclusive flags or isolating a risky bring-up change (e.g., `cpus=8` USB handover).
- **Secrets & local artifacts:** Never commit, push, or print device identities, SSH keys, signing material, disk images, firmware blobs, logs, or build artifacts.
- **Open technical approach:** There are no project-level restrictions on studying or reusing ideas, code, or patterns from other projects (including Liter8, AppleAuthStore, and similar ports), on ad-hoc signing (`codesign --force --sign - --pagesize 16384`) this project's components, or on adding kernel patches needed for functionality. Use the cleanest root-cause, maintainable fix.

## References

- [README.md](README.md) — full setup, inputs layout, SSH, power/sensor diagnostics, boot/flash procedures, and hardware status.
- [docs/ipa-wan.md](docs/ipa-wan.md) — SM7475 IPA 5.1, queue, and bandwidth notes.
- [source_origins.json](source_origins.json) & [upstream_revisions.json](upstream_revisions.json) — pinned component and upstream revisions.
- [board.toml](board.toml) — boot arguments, device tree config, and partition sizes.
