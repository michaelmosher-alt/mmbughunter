#!/usr/bin/env bash
# Repro: apps.cleanup = "uninstall" removes a package that the config names in
# android.batteryOptimization.unexempt (manifest android.deviceidleUnexempt).
# Device-free: a fake adb serves a device with one third-party app,
# org.example.keepme, that is on the user battery-optimization allowlist.
# Usage: repro.sh /path/to/nix-android
set -euo pipefail
src=$(cd "${1:?usage: repro.sh NIX_ANDROID_CHECKOUT}" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

cat > "$tmp/adb" <<'ADB'
#!/usr/bin/env bash
shift 2                                   # -s SERIAL
if [ "$1" = uninstall ]; then echo "uninstall ${*: -1}" >> "$T/writes"; echo Success; exit 0; fi
cmd=$(printf '%s' "$2" | tr -d "'")
case $cmd in
"getprop ro.product.cpu.abi") echo x86_64 ;;
"pm list packages --show-versioncode --user 0"|"pm list packages -3 --show-versioncode --user 0")
  echo "package:org.example.keepme versionCode:7" ;;
"cmd deviceidle whitelist") echo "user,org.example.keepme,10123" ;;
"cmd deviceidle whitelist -"*) echo "${cmd} " >> "$T/writes"; echo "Removed" ;;
*) echo "$cmd" >> "$T/writes" ;;
esac
ADB
chmod +x "$tmp/adb"
export T=$tmp
: > "$tmp/writes"

jq -n '{
  manifestVersion: 6,
  device: {name: "repro", user: 0, abi: "x86_64"},
  apps: {managed: [], attended: [], play: [], cleanup: "uninstall", reown: false},
  android: {
    settings: {global: {}, secure: {}, system: {}}, darkMode: null, roles: {},
    disabled: [], suspended: [], unsuspended: [], permissions: {}, appOps: {},
    locales: {}, inputMethod: {enabled: [], disabled: [], default: null},
    dataSaver: {enabled: null}, appLinks: {}, doNotDisturb: {mode: null},
    deviceidleExempt: [], deviceidleUnexempt: ["org.example.keepme"]
  }}' > "$tmp/manifest.json"

echo "--- plan"
NIX_ANDROID_ADB="$tmp/adb" bash "$src/engine/converge.sh" "$tmp/manifest.json" --serial fake || echo "(exit $?)"
echo "--- switch"
NIX_ANDROID_ADB="$tmp/adb" XDG_STATE_HOME="$tmp/state" bash "$src/engine/converge.sh" "$tmp/manifest.json" --apply --serial fake || echo "(exit $?)"
echo "--- device writes"
cat "$tmp/writes"
if grep -qx "uninstall org.example.keepme" "$tmp/writes"; then
  echo "BUG: cleanup uninstalled org.example.keepme, which the config declares in deviceidleUnexempt"
  exit 1
fi
echo "OK: the declared package was kept"
