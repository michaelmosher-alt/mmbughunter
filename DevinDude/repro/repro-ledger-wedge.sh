#!/usr/bin/env bash
# Repro: a switch interrupted between committing generation N's manifest
# (ln) and committing its ledger line (mv) wedges the generation ledger: every
# later successful switch prints "generation N already exists; not recording",
# so `status` and `generations` stay frozen at N-1 forever.
# The crash is injected with SIGKILL the moment N.json appears, the way a
# Ctrl-C, laptop sleep or power loss can land. Device-free: a fake adb serves
# a device that already matches a settings-only manifest.
# Usage: repro.sh /path/to/nix-android
set -euo pipefail
src=$(cd "${1:?usage: repro.sh NIX_ANDROID_CHECKOUT}" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/adb" <<'ADB'
#!/usr/bin/env bash
shift 2
cmd=$(printf '%s' "$2" | tr -d "'")
case $cmd in
"getprop ro.product.cpu.abi") echo x86_64 ;;
"getprop ro.build.fingerprint") echo "google/sdk/emu:15/1:userdebug/dev-keys" ;;
"getprop ro.build.version.incremental") echo 1 ;;
"settings get --user 0 global nx_flag") echo 1 ;;
*) echo "unexpected: $cmd" >&2; exit 1 ;;
esac
ADB
chmod +x "$tmp/adb"
jq -n '{manifestVersion: 6, device: {name: "repro", user: 0, abi: "x86_64"},
  apps: {managed: [], attended: [], play: [], cleanup: "none", reown: false},
  android: {settings: {global: {nx_flag: "1"}, secure: {}, system: {}}, darkMode: null, roles: {},
    disabled: [], suspended: [], unsuspended: [], permissions: {}, appOps: {}, locales: {},
    inputMethod: {enabled: [], disabled: [], default: null}, dataSaver: {enabled: null},
    appLinks: {}, doNotDisturb: {mode: null}, deviceidleExempt: [], deviceidleUnexempt: []}}' > "$tmp/m.json"
export NIX_ANDROID_ADB=$tmp/adb XDG_STATE_HOME=$tmp/state
state=$tmp/state/nix-android/repro
switch() { bash "$src/engine/converge.sh" "$tmp/m.json" --apply --record --serial fake; }

echo "--- switch 1 (records generation 1)"; switch
echo "--- switch 2, killed after 2.json is committed but before its ledger line"
for attempt in $(seq 1 200); do
  setsid bash "$src/engine/converge.sh" "$tmp/m.json" --apply --record --serial fake >/dev/null 2>&1 &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [ -e "$state/generations/2.json" ]; then kill -9 -- -"$pid" 2>/dev/null; break; fi
  done
  wait "$pid" 2>/dev/null || true
  [ "$(wc -l < "$state/log.jsonl")" -eq 1 ] && [ -e "$state/generations/2.json" ] && break
  # the kill missed the window (log already committed): reset and retry
  rm -rf "$state"; switch >/dev/null 2>&1
done
echo "ledger lines: $(wc -l < "$state/log.jsonl"); generation files: $(ls "$state/generations" | grep -v '^\.' | tr '\n' ' ')"
echo "--- switches 3..5 (device converged, each exits 0)"
for i in 3 4 5; do switch; echo "(exit $?)"; done
echo "--- ledger after"
cat "$state/log.jsonl"
if [ "$(wc -l < "$state/log.jsonl")" -eq 1 ]; then
  echo "BUG: three successful switches recorded nothing; the ledger is stuck at generation 1"
  exit 1
fi
