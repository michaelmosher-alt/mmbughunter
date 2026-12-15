# nix-android convergence engine: Antithesis findings

Deterministic simulation testing of [devindudeman/nix-android](https://github.com/devindudeman/nix-android)
at `main` `321707a`. The project has no tagged release, so `main` is the latest. The system under
test is nix-android's controller side, run unmodified:
`engine/converge.sh` (`plan`, `switch`), `engine/generations.sh` (the generation ledger),
`scripts/bootstrap.sh` and `scripts/assist-play.sh`.

> Status: preliminary. The findings come from one 30-minute Antithesis run plus device-free repros, and they haven't been reported upstream.

## Summary

| # | Finding | Impact | Status |
|---|---------|--------|--------|
| 1 | `apps.cleanup = "uninstall"` uninstalls an app the config names in `batteryOptimization.unexempt` | High | Confirmed in the run (7 examples), with a deterministic repro |
| 2 | `switch` reports success and records a generation when an upgrade makes declared permission flags unsatisfiable; the next `plan` fails | Medium | Confirmed in the run (3 examples), with a deterministic repro |
| 3 | A switch interrupted between committing `N.json` and its ledger line wedges the generation ledger permanently | Medium-low | Confirmed by a crash-injection repro and by the updated workload locally. The run's random kills didn't hit the window |

These guarantees held across the run, with about 125 to 140 checks each and no failures:
- `plan` never writes to the device.
- Exit codes stay within the documented 0 to 4 contract.
- `switch` never exits 3.
- `switch` writes only what its plan lists.
- The engine never attempts a downgrade.
- Apps are removed only when `cleanup = "uninstall"`.
- A successful switch leaves the device satisfying the config.
- Exit 4 happens exactly when a Play or attended app is missing.
- Refused or blocked runs write nothing.
- Interrupted switches converge on rerun.

Run `eb41b61f0a134832e98b924423d0472e-69-2`: basic_test, 24 compute hours (about 30 minutes) on the
standard tier, with `high_availability` faults (kills, partitions and pauses of the phone). It completed in 35 minutes.
Evidence is in [`evidence/`](evidence/), and repros are in [`repro/`](repro/). Each repro takes a nix-android checkout:
`repro/<script>.sh /path/to/nix-android`. It exits 1 when it reproduces the bug.

## 1. Cleanup uninstalls a package the config names in `batteryOptimization.unexempt` (HIGH)

**What happens:** with `apps.cleanup = "uninstall"`, a third-party app listed only in
`android.batteryOptimization.unexempt` is planned as `remove` and uninstalled. The same plan
also lists `idle-no <pkg>`, which un-exempts the app it is about to delete.

```text
remove   org.example.keepme
idle-no  org.example.keepme (battery-optimization unexempt)
uninstalling org.example.keepme...
✓ applied 2 changes
```

**In the run:** property "cleanup never uninstalls a package the config declares or references"
failed 7 times, for 5 different apps. Every one of them was named only in
`deviceidleUnexempt`. For example, at moment `(-6520427677003179527, 95.64)` a `bootstrap`
uninstalled `org.fdroid.fdroid`, and `runs exec` at that moment shows the manifest's only reference
to it is `"deviceidleUnexempt": ["org.fdroid.fdroid"]`.

**Root cause:** `engine/converge.sh` builds its "referenced packages are declarations too:
cleanup must preserve them" set from suspended, unsuspended, `deviceidleExempt`, roles,
permissions, app-ops, locales, app-links and IMEs. `deviceidleUnexempt` is missing from that jq
list. The Nix layer does count it: `lib/default.nix` puts
`cfg.android.batteryOptimization.unexempt` in `referencedPackages`. So an ordinary `phone.nix` produces this manifest:

```nix
apps.cleanup = "uninstall";
android.batteryOptimization.unexempt = [ "org.example.keepme" ];
```

**Impact:** an app the user explicitly configured is uninstalled, and its data goes with it. This is the
destructive action the docs fence most carefully. `cleanup = "uninstall"` is opt-in, which limits the
blast radius. The obvious fix is to add `.android.deviceidleUnexempt[]` to the referenced list. The
missing-reference preflight would then also apply to it, as the docs promise for "battery exemption".

**Repro:** [`repro/repro-cleanup-uninstalls-unexempt.sh`](repro/repro-cleanup-uninstalls-unexempt.sh).
It is device-free, uses a fake adb, and reproduces every time. Output is in
[`evidence/repro-cleanup-uninstalls-unexempt.txt`](evidence/repro-cleanup-uninstalls-unexempt.txt).

## 2. `switch` succeeds on permission flags that its own upgrade made unsatisfiable (MEDIUM)

**What happens:** the config declares `android.permissions.<pkg>.flags.<perm>` for a managed app.
The locked version is newer than the installed one and no longer requests `<perm>`. `switch`
plans `permflag ... (after upgrade)`, upgrades the app, then runs
`pm clear-permission-flags` / `set-permission-flags`. Android silently ignores those for an
unrequested permission; `docs/USING.md` says so itself. `switch` prints `✓ applied`, exits 0 and
records a generation. The very next `plan` fails:

```text
--- switch
upgrade  org.example.app (1→2)
permflag org.example.app android.permission.READ_CONTACTS (revoke-when-requested → none) (after upgrade)
✓ applied 2 changes
recorded generation 1 for 'repro'
(switch exit 0)
--- plan right after
org.example.app does not request android.permission.READ_CONTACTS: android.permissions."org.example.app" cannot be satisfied
(plan exit 1)
```

**In the run:** property "plan right after a successful switch is in sync" failed 3 times, all
on `com.vendor.camera` upgrades that dropped `CAMERA` or `READ_CONTACTS`. One example is at moment
`(6656951726738650437, 28.77)`, with switch output in the assertion details.

**Root cause:** `docs/USING.md` promises that for an app installed or upgraded by the same apply,
the requested-permission check "runs after its install". The grant and revoke apply loops do
re-read `dumpsys package` after a failure. The `todo_permflag` loop doesn't: it cannot see a
failure, because the shell command succeeds as a no-op. Planning skips `require_requested` for
packages in `changing[]`, so nothing ever checks the new APK.

**Impact:** this breaks the exit-code contract ("0 = applied successfully") and the
switch-then-plan idempotence the docs ask users to rely on. It leaves a generation receipt for a
state the device never reached. Afterwards, every `plan`, `switch` and `status` fails with
exit 1 until the config changes. Apps dropping a permission between versions is ordinary, so
any config with flags on such an app hits this deterministically on that upgrade.

**Repro:** [`repro/repro-flags-after-upgrade.sh`](repro/repro-flags-after-upgrade.sh). Output is in
[`evidence/repro-flags-after-upgrade.txt`](evidence/repro-flags-after-upgrade.txt).

## 3. A crash between the manifest commit and the ledger commit wedges the generation ledger (MEDIUM-LOW)

**What happens:** `record_generation` (`engine/generations.sh`) hard-links the staged manifest to
`generations/N.json` (`ln`) and only then commits the `log.jsonl` line (`mv`). If the process dies
in between, through Ctrl-C, a laptop sleeping or power loss, `N.json` exists but the ledger still
ends at `N-1`. Every later switch computes `n = max(ledger) + 1 = N`, finds `N.json`, prints
`warning: generation N already exists; not recording` and exits 0. Nothing is ever recorded
again:

```text
--- switches 3..5 (device converged, each exits 0)
✓ device matches manifest
warning: generation 2 already exists; not recording
(exit 0)
... (same for every later switch)
```

The comment there says "a crash can leave an unreferenced manifest, never a log entry without
one". That holds, but the unreferenced manifest then blocks every future generation number.

**Consequence observed with the workload:** `android-rebuild status` re-plans the last logged
generation. After the wedge, it keeps checking an old config against a device that has since
converged to the new one. It reports phantom drift (14 changes in one local timeline) and
exits 3 even though nothing drifted. `generations` freezes.

**Evidence:** the crash-injection repro
[`repro/repro-ledger-wedge.sh`](repro/repro-ledger-wedge.sh) kills a real switch the moment
`2.json` appears, then runs three successful switches that all record nothing
([`evidence/repro-ledger-wedge.txt`](evidence/repro-ledger-wedge.txt)). The Antithesis run's
`kill_stage` mode killed switches before the `ln`, which is harmless, so it never hit this window.
The updated workload adds a `kill_commit` crash point. Locally, it fails "a successful switch records
the next generation", and the stale-status and bootstrap-ledger assertions follow.

**Impact:** needs a crash in a window a few milliseconds wide, so it is rare. But it is permanent
and silent apart from a warning: drift tracking stops working until someone deletes the orphan
file. Possible fixes: number from `max(ledger, existing N.json)`, or treat an existing
unreferenced `N.json` as reclaimable.

## How the workload works

The phone is a simulated adb device. Every guarantee checked here lives in the controller-side
engine, and the engine only sees the phone through `adb` output, so the simulator answers each adb
command the engine sends in the exact formats the repository's own fixtures captured from the AOSP
emulator, a stock Pixel and a GrapheneOS Pixel. It follows Android semantics the project documents:
- `settings put global zen_mode` is silently ignored.
- `pm set-permission-flags` on an unrequested permission is a no-op.
- The installer of record is null when the installer isn't installed.
- Downgrades are refused.

Its state persists across Antithesis kills, which act like reboots. A real emulator can't run in the
simulation environment.

- **SUT:** `converge.sh` / `generations.sh` / `bootstrap.sh` / `assist-play.sh`, unmodified,
  reached through `NIX_ANDROID_ADB`.
- **Driver (Python, hegel):** draws configs within the manifest schema (v3 to v6, all option groups,
  setting values with shell metacharacters). It runs plan, switch, status and bootstrap. It kills
  switches at random times and at ledger commit points. It changes the phone behind
  nix-android's back the way a person or Play would: uninstalls, Play updates, toggles, OTAs.
- **Oracle:** each result is judged against the device's ground-truth state and the documented
  contract.
- **Faults:** Antithesis partitions, pauses and kills the phone container. The driver is excluded.

Layout: [`workload/`](workload/). It belongs at `antithesis/nixdroid/` inside a nix-android
checkout, because its Dockerfiles copy `engine/` and `scripts/` from the repo root. Use
`scripts/local.sh` for the local loop and `scripts/launch.sh 24` to launch.

**Workload false positives found and fixed (not bugs):** a race between concurrent drift and
the "plan pending"/"status clean" checks (5 examples in the run), and an `always(False)`
recovery check that should have been `unreachable`. It failed at the end of the run as "never reached",
meaning the phone always came back once faults stopped.

**Limits:**
- The simulator is not Android. Each finding above was re-checked against Android behavior the
  repository itself documents, and none of them depends on simulator-only behavior.
- Bash can't be coverage-instrumented. Antithesis saw coverage only for the Python driver and simulator.
- Not tested: `update` (lock resolution and F-Droid signing), `import`, the Nix evaluator, and signer
  preflight with `apksigner`.
