#!/usr/bin/env bash
# Repro: a switch that upgrades a managed app to a version that no longer
# requests a permission, while the config declares flags for that permission,
# reports success (exit 0, "✓ applied", generation recorded) although the
# flags were never applied: `pm clear-permission-flags` silently no-ops for an
# unrequested permission. The very next plan then fails with exit 1
# ("does not request ... cannot be satisfied").
# Device-free: a fake adb serves org.example.app v1 (requests READ_CONTACTS,
# flag REVOKE_WHEN_REQUESTED); installing the locked v2 swaps in a dump
# without READ_CONTACTS, as Android does after such an upgrade.
# Usage: repro.sh /path/to/nix-android
set -euo pipefail
src=$(cd "${1:?usage: repro.sh NIX_ANDROID_CHECKOUT}" && pwd)
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
pkg=org.example.app
dump() { # $1=versionCode $2=runtime permission lines
  printf '%s\n' "Packages:" "  Package [$pkg] (1a2b):" "    versionCode=$1 minSdk=26 targetSdk=34" \
    "    installerPackageName=null" "    install permissions:" "      android.permission.INTERNET: granted=true" \
    "    User 0: ceDataInode=1 installed=true hidden=false suspended=false enabled=0" "      runtime permissions:"
  printf '%s\n' "$2"
}
dump 1 '        android.permission.READ_CONTACTS: granted=false, flags=[ REVOKE_WHEN_REQUESTED ]
        android.permission.CAMERA: granted=false, flags=[ ]' > "$tmp/dump"
dump 2 '        android.permission.CAMERA: granted=false, flags=[ ]' > "$tmp/dump.v2"
echo 1 > "$tmp/version"
cat > "$tmp/adb" <<'ADB'
#!/usr/bin/env bash
shift 2
if [ "$1" = install ]; then echo "install ${*: -1}" >> "$T/writes"; mv "$T/dump.v2" "$T/dump"; echo 2 > "$T/version"; echo Success; exit 0; fi
cmd=$(printf '%s' "$2" | tr -d "'")
case $cmd in
"getprop ro.product.cpu.abi") echo x86_64 ;;
getprop*) echo 1 ;;
"pm list packages --show-versioncode --user 0"|"pm list packages -3 --show-versioncode --user 0")
  echo "package:org.example.app versionCode:$(cat "$T/version")" ;;
"dumpsys package org.example.app") cat "$T/dump" ;;
"dumpsys window policy") echo "showing=false" ;;
"pm set-permission-flags "*|"pm clear-permission-flags "*)
  echo "$cmd" >> "$T/writes" ;;   # Android: silent no-op for an unrequested permission
*) echo "unexpected: $cmd" >&2; exit 1 ;;
esac
ADB
chmod +x "$tmp/adb"
touch "$tmp/app-v2.apk"
export T=$tmp NIX_ANDROID_ADB=$tmp/adb XDG_STATE_HOME=$tmp/state
jq -n --arg apk "$tmp/app-v2.apk" '{manifestVersion: 6, device: {name: "repro", user: 0, abi: "x86_64"},
  apps: {managed: [{package: "org.example.app", versionCode: 2, apk: $apk, installer: null}],
         attended: [], play: [], cleanup: "none", reown: false},
  android: {settings: {global: {}, secure: {}, system: {}}, darkMode: null, roles: {},
    disabled: [], suspended: [], unsuspended: [],
    permissions: {"org.example.app": {grant: [], revoke: [], flags: {"android.permission.READ_CONTACTS": []}}},
    appOps: {}, locales: {}, inputMethod: {enabled: [], disabled: [], default: null},
    dataSaver: {enabled: null}, appLinks: {}, doNotDisturb: {mode: null},
    deviceidleExempt: [], deviceidleUnexempt: []}}' > "$tmp/m.json"

echo "--- switch"
set +e
bash "$src/engine/converge.sh" "$tmp/m.json" --apply --record --serial fake; sw=$?
echo "(switch exit $sw)"
echo "--- plan right after"
bash "$src/engine/converge.sh" "$tmp/m.json" --serial fake; pl=$?
echo "(plan exit $pl)"
set -e
echo "--- device writes"; cat "$tmp/writes"
if [ "$sw" -eq 0 ] && [ "$pl" -ne 0 ]; then
  echo "BUG: switch reported success and recorded a generation, but the declared flags can never apply and the next plan fails (exit $pl)"
  exit 1
fi
