"""Simulated Android device for the nix-android Antithesis workload.

It stands in for an adb-authorized phone: owner user 0 seen through adb shell
uid 2000. It answers exactly the adb commands nix-android's converge engine,
bootstrap and Play assistant send, in the output formats the repository's own
fixtures capture from the AOSP emulator, a stock Pixel and a GrapheneOS Pixel
(scripts/test-read-state.sh, scripts/test-converge-plan.sh,
scripts/test-package-snapshot.py, docs/PRIMITIVES.md).

State lives in /data/device.json and is rewritten atomically (fsync + rename)
on every mutation, so a container kill is a graceful reboot that keeps every
acknowledged write. Every adb command is appended to /data/cmdlog.jsonl with
the invocation id the fake adb client sends, so the driver can attribute
device writes to one engine run.

HTTP API (all JSON):
  POST /adb             {serial, inv, argv, apk?}  -> {stdout, stderr, rc}
  GET  /state                                       -> device state
  POST /admin/reset     {state}                     (timeline setup)
  POST /admin/drift     {id, op, ...}               (a person or the OS acting
                                                      on the phone, idempotent)
  GET  /log?inv=ID                                  -> commands of one invocation
  GET  /ready
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from antithesis.assertions import always, reachable, sometimes, unreachable

DATA = os.environ.get("DEVICE_DATA", "/data")
STATE_PATH = os.path.join(DATA, "device.json")
LOG_PATH = os.path.join(DATA, "cmdlog.jsonl")
SERIAL = os.environ.get("DEVICE_SERIAL", "emulator-5554")

lock = threading.Lock()
state: dict = {}
applied_drift: set = set()

ROLE_IDS = {
    "android.app.role.BROWSER",
    "android.app.role.SMS",
    "android.app.role.DIALER",
    "android.app.role.HOME",
}
PLATFORM_FLAGS = {
    "revoke-when-requested": "REVOKE_WHEN_REQUESTED",
    "revoked-compat": "REVOKED_COMPAT",
    "user-fixed": "USER_FIXED",
    "user-set": "USER_SET",
    "review-required": "REVIEW_REQUIRED",
}
APPOP_MODES = {"allow", "ignore", "deny", "default", "foreground"}
DND_ARG_TO_ZEN = {"off": "0", "priority": "1", "none": "2", "alarms": "3"}


def empty_state() -> dict:
    return {
        "props": {
            "ro.product.cpu.abi": "x86_64",
            "ro.build.fingerprint": "google/sdk_gphone64_x86_64/emu64xa:15/AE3A.240806.005/1:userdebug/dev-keys",
            "ro.build.version.incremental": "1",
        },
        "packages": {},
        "settings": {"global": {}, "secure": {}, "system": {}},
        "night": "no",
        "roles": {},
        "data_saver": False,
        "idle_system": [],
        "idle_user": [],
        "keyguard": False,
        "ime_enabled": [],
        "boot": 0,
    }


# ---------------------------------------------------------------- persistence


def load() -> None:
    global state
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            state = json.load(f)
        state["boot"] = state.get("boot", 0) + 1
        persist()
        print(f"devicesim: booted (boot {state['boot']}) with {len(state['packages'])} packages", flush=True)
        reachable("the simulated device reboots with its persisted state", {"boot": state["boot"]})
    else:
        state = empty_state()
        persist()
        print("devicesim: first boot, empty device", flush=True)


def persist() -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, STATE_PATH)


def log_cmd(entry: dict) -> None:
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")
        f.flush()
        os.fsync(f.fileno())


# ---------------------------------------------------------------- helpers


def pkg(name: str) -> dict | None:
    return state["packages"].get(name)


def installed(name: str) -> bool:
    return name in state["packages"]


class Result:
    def __init__(self, stdout: str = "", stderr: str = "", rc: int = 0, write: bool = False):
        self.stdout = stdout
        self.stderr = stderr
        self.rc = rc
        self.write = write


def ok(stdout: str = "", write: bool = False) -> Result:
    return Result(stdout, "", 0, write)


def java_exception(cmd: str, text: str) -> Result:
    return Result("", f"Exception occurred while executing '{cmd}':\n{text}\n", 255)


def lines(xs) -> str:
    return "".join(x + "\n" for x in xs)


def strip_user(args: list[str]) -> tuple[list[str], str | None]:
    """Remove a `--user N` pair, returning the rest and N."""
    out = []
    user = None
    i = 0
    while i < len(args):
        if args[i] == "--user" and i + 1 < len(args):
            user = args[i + 1]
            i += 2
            continue
        out.append(args[i])
        i += 1
    return out, user


def bad_user(user: str | None) -> bool:
    return user not in (None, "0", "current")


# ---------------------------------------------------------------- dumps


def flags_str(flags: list[str]) -> str:
    return "[ " + "|".join(PLATFORM_FLAGS.get(f, f) for f in flags) + " ]"


def dumpsys_package(name: str) -> str:
    p = pkg(name)
    if p is None:
        # AOSP prints the (empty) resolver tables and no Package entry.
        return "Activity Resolver Table:\n  Non-Data Actions:\n\nDexopt state:\n  Unable to find package: " + name + "\n"
    out = ["Activity Resolver Table:", "  Non-Data Actions:", "      android.intent.action.MAIN:", f"        1a2b {name}/.Main filter 3c4d", ""]
    out += ["Packages:", f"  Package [{name}] (5e6f7a):"]
    out.append(f"    versionCode={p['version']} minSdk=26 targetSdk=34")
    out.append(f"    installerPackageName={p.get('installer') or 'null'}")
    if p["install_perms"]:
        out.append("    install permissions:")
        for perm, granted in sorted(p["install_perms"].items()):
            out.append(f"      {perm}: granted={'true' if granted else 'false'}")
    enabled = 3 if p["disabled"] else 0
    out.append(
        f"    User 0: ceDataInode=4242 installed=true hidden=false suspended={'true' if p['suspended'] else 'false'} enabled={enabled}"
    )
    out.append("      installReason=0")
    if p["suspended"]:
        out.append("    Suspend params:")
        out.append("      suspendingPackage=<0>com.android.shell dialogInfo=null quarantined=false")
        out.append("")
    out.append("      gids=[3003]")
    if p["runtime"]:
        out.append("      runtime permissions:")
        for perm, st in sorted(p["runtime"].items()):
            out.append(
                f"        {perm}: granted={'true' if st['granted'] else 'false'}, flags={flags_str(st['flags'])}"
            )
    out.append("")
    return "\n".join(out) + "\n"


def app_links_dump(name: str) -> str:
    p = pkg(name)
    if p is None:
        return ""
    out = [f"  {name}:", "    ID: 0a1b2c3d-0000-0000-0000-000000000000", "    Signatures: [AB:CD]", "    Domain verification state:"]
    for d in p["domains"]:
        out.append(f"      {d}: none")
    out.append("    User 0:")
    out.append(f"      Verification link handling allowed: {'true' if p['links_allowed'] else 'false'}")
    out.append("      Selection state:")
    enabled = [d for d in p["domains"] if d in p["links_selected"]]
    disabled = [d for d in p["domains"] if d not in p["links_selected"]]
    if enabled:
        out.append("        Enabled:")
        out += [f"          {d}" for d in enabled]
    if disabled:
        out.append("        Disabled:")
        out += [f"          {d}" for d in disabled]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- install


def install(apk: dict, args: list[str]) -> Result:
    """adb install [-r] [-i INSTALLER] [--user 0] APK"""
    installer = None
    replace = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-r":
            replace = True
        elif a == "-i":
            installer = args[i + 1]
            i += 1
        elif a == "--user":
            i += 1
        elif a.startswith("-"):
            return Result("", f"adb: unknown install option {a}\n", 1)
        i += 1
    name = apk["package"]
    cur = pkg(name)
    if cur is not None and not replace:
        return Result("Performing Streamed Install\n", "adb: failed to install: Failure [INSTALL_FAILED_ALREADY_EXISTS]\n", 1)
    if cur is not None and cur["version"] > apk["versionCode"]:
        return Result(
            "Performing Streamed Install\n",
            f"adb: failed to install: Failure [INSTALL_FAILED_VERSION_DOWNGRADE: Downgrade detected: Update version code {apk['versionCode']} is older than current {cur['version']}]\n",
            1,
        )
    # Android records the installer of record only when the named package is
    # installed at install time; otherwise it silently records null.
    recorded = installer if (installer and installed(installer)) else None
    runtime = {}
    for perm in apk.get("runtime", []):
        prev = cur["runtime"].get(perm) if cur else None
        runtime[perm] = prev if prev else {"granted": False, "flags": []}
    install_perms = {perm: bool(g) for perm, g in apk.get("install", {}).items()}
    if cur is None:
        p = {
            "version": apk["versionCode"],
            "third_party": True,
            "installer": recorded,
            "disabled": False,
            "suspended": False,
            "runtime": runtime,
            "install_perms": install_perms,
            "appops": {},
            "locales": [],
            "domains": list(apk.get("domains", [])),
            "links_allowed": True,
            "links_selected": [],
            "imes": list(apk.get("imes", [])),
            "apk_signer": apk.get("signer", "a"),
        }
        state["packages"][name] = p
    else:
        if cur.get("apk_signer", "a") != apk.get("signer", "a"):
            return Result(
                "Performing Streamed Install\n",
                f"adb: failed to install: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Existing package {name} signatures do not match newer version; ignoring!]\n",
                1,
            )
        cur["version"] = apk["versionCode"]
        cur["installer"] = recorded
        cur["runtime"] = runtime
        cur["install_perms"] = install_perms
        cur["domains"] = list(apk.get("domains", []))
        cur["links_selected"] = [d for d in cur["links_selected"] if d in cur["domains"]]
        cur["imes"] = list(apk.get("imes", []))
        # An enabled IME the new version no longer ships disappears.
        state["ime_enabled"] = [c for c in state["ime_enabled"] if c.split("/")[0] != name or c in cur["imes"]]
    return Result("Performing Streamed Install\nSuccess\n", "", 0, True)


def uninstall_pkg(name: str) -> None:
    state["packages"].pop(name, None)
    state["idle_user"] = [p for p in state["idle_user"] if p != name]
    state["ime_enabled"] = [c for c in state["ime_enabled"] if c.split("/")[0] != name]
    for role, holder in list(state["roles"].items()):
        if holder == name:
            state["roles"][role] = None
    if state["settings"]["secure"].get("default_input_method", "").split("/")[0] == name:
        state["settings"]["secure"].pop("default_input_method", None)


def uninstall(args: list[str]) -> Result:
    rest, user = strip_user(args)
    rest = [a for a in rest if a != "-k"]
    if len(rest) != 1:
        return Result("", "adb: usage: adb uninstall [-k] PACKAGE\n", 1)
    name = rest[0]
    p = pkg(name)
    if p is None:
        return Result("Failure [DELETE_FAILED_INTERNAL_ERROR]\n", "", 1)
    uninstall_pkg(name)
    return Result("Success\n", "", 0, True)


# ---------------------------------------------------------------- shell


def shell(argv: list[str]) -> Result:
    if not argv:
        return Result("", "", 0)
    cmd = argv[0]
    args = argv[1:]
    handler = SHELL.get(cmd)
    if handler is None:
        unreachable("the simulated device never receives an unmodeled shell command", {"argv": argv})
        return Result("", f"/system/bin/sh: {cmd}: inaccessible or not found\n", 127)
    return handler(args)


def sh_getprop(args):
    if len(args) != 1:
        return ok("")
    return ok(state["props"].get(args[0], "") + "\n")


def pm_list_packages(args):
    rest, user = strip_user(args)
    if bad_user(user):
        return Result("", f"Error: user {user} not found\n", 255)
    third = disabled_only = versions = show_installer = False
    filt = None
    for a in rest:
        if a == "-3":
            third = True
        elif a == "-d":
            disabled_only = True
        elif a == "--show-versioncode":
            versions = True
        elif a == "-i":
            show_installer = True
        elif a.startswith("-"):
            return Result("", f"Error: Unknown option: {a}\n", 255)
        else:
            filt = a
    out = []
    for name in sorted(state["packages"]):
        p = state["packages"][name]
        if third and not p["third_party"]:
            continue
        if disabled_only and not p["disabled"]:
            continue
        if filt is not None and filt not in name:
            continue
        line = f"package:{name}"
        if versions:
            line += f" versionCode:{p['version']}"
        if show_installer:
            line += f"  installer={p.get('installer') or 'null'}"
        out.append(line)
    return ok(lines(out))


def pm(args):
    if not args:
        return Result("", "usage: pm ...\n", 255)
    sub, rest = args[0], args[1:]
    if sub == "list" and rest[:1] == ["packages"]:
        return pm_list_packages(rest[1:])
    rest, user = strip_user(rest)
    if bad_user(user):
        return Result("", f"Error: user {user} not found\n", 255)
    if sub == "path":
        p = pkg(rest[0]) if rest else None
        return ok(f"package:/data/app/{rest[0]}-1/base.apk\n") if p else Result("", "", 1)
    if sub == "disable-user":
        p = pkg(rest[-1]) if rest else None
        if p is None:
            return java_exception("disable-user", f"java.lang.IllegalArgumentException: Unknown package: {rest[-1] if rest else ''}")
        p["disabled"] = True
        return ok(f"Package {rest[-1]} new state: disabled-user\n", True)
    if sub == "enable":
        p = pkg(rest[-1]) if rest else None
        if p is None:
            return java_exception("enable", "java.lang.IllegalArgumentException: Unknown package")
        p["disabled"] = False
        return ok(f"Package {rest[-1]} new state: enabled\n", True)
    if sub in ("grant", "revoke"):
        if len(rest) != 2:
            return Result("", "Error: no package or permission specified\n", 255)
        name, perm = rest
        p = pkg(name)
        if p is None:
            return java_exception(sub, f"java.lang.IllegalArgumentException: Unknown package: {name}")
        if perm in p["runtime"]:
            p["runtime"][perm]["granted"] = sub == "grant"
            return ok("", True)
        if perm in p["install_perms"]:
            return java_exception(
                sub, f"java.lang.SecurityException: Permission {perm} requested by {name} is not a changeable permission type"
            )
        return java_exception(sub, f"java.lang.SecurityException: Package {name} has not requested permission {perm}")
    if sub in ("set-permission-flags", "clear-permission-flags"):
        if len(rest) < 3:
            return Result("", "Error: no flags specified\n", 255)
        name, perm, flags = rest[0], rest[1], rest[2:]
        p = pkg(name)
        if p is None:
            return java_exception(sub, f"java.lang.IllegalArgumentException: Unknown package: {name}")
        for fl in flags:
            if fl not in PLATFORM_FLAGS:
                return Result("", f"Error: unknown flag {fl}\n", 255)
        st = p["runtime"].get(perm)
        if st is None:
            # AOSP silently does nothing for an unrequested permission.
            return ok("", True)
        cur = set(st["flags"])
        if sub == "set-permission-flags":
            cur |= set(flags)
        else:
            cur -= set(flags)
        st["flags"] = sorted(cur)
        return ok("", True)
    if sub in ("suspend", "unsuspend"):
        name = rest[-1] if rest else ""
        p = pkg(name)
        if p is None:
            return java_exception(sub, f"java.lang.IllegalArgumentException: Unknown package: {name}")
        p["suspended"] = sub == "suspend"
        return ok(f"Package {name} new suspended state: {'true' if p['suspended'] else 'false'}\n", True)
    if sub == "get-app-links":
        name = rest[-1] if rest else ""
        if pkg(name) is None:
            return java_exception(sub, f"java.lang.IllegalArgumentException: Unknown package: {name}")
        return ok(app_links_dump(name))
    if sub == "set-app-links-allowed":
        # --package P true|false
        if len(rest) != 3 or rest[0] != "--package" or rest[2] not in ("true", "false"):
            return Result("", "Error: bad arguments\n", 255)
        p = pkg(rest[1])
        if p is None:
            return java_exception(sub, "android.content.pm.PackageManager$NameNotFoundException")
        p["links_allowed"] = rest[2] == "true"
        return ok("", True)
    if sub == "set-app-links-user-selection":
        if len(rest) < 4 or rest[0] != "--package" or rest[2] not in ("true", "false"):
            return Result("", "Error: bad arguments\n", 255)
        p = pkg(rest[1])
        if p is None:
            return java_exception(sub, "android.content.pm.PackageManager$NameNotFoundException")
        domains = rest[3:]
        for d in domains:
            if d not in p["domains"]:
                return java_exception(sub, f"java.lang.IllegalArgumentException: Domain {d} is not declared by {rest[1]}")
        sel = set(p["links_selected"])
        if rest[2] == "true":
            # A domain may be selected by only one package per user: the
            # previous owner loses it.
            for other_name, other in state["packages"].items():
                if other_name != rest[1]:
                    other["links_selected"] = [x for x in other["links_selected"] if x not in domains]
            sel |= set(domains)
        else:
            sel -= set(domains)
        p["links_selected"] = sorted(sel)
        return ok("", True)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["pm"] + args})
    return Result("", f"Unknown command: {sub}\n", 255)


def settings(args):
    """Mirrors SettingsService.MyShellCommand: `--user N` is recognized
    anywhere in the argument stream; then verb, namespace, key, value."""
    user = None
    verb = ns = key = value = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--user":
            if user is not None or i + 1 >= len(args):
                return Result("", "Invalid user: --user specified more than once\n", 255)
            user = args[i + 1]
            i += 2
            continue
        if verb is None:
            verb = a
        elif ns is None:
            ns = a
        elif key is None:
            key = a
        elif value is None:
            value = a
        i += 1
    if bad_user(user):
        return Result("", f"Error: user {user} not found\n", 255)
    if ns is not None and ns not in state["settings"]:
        return Result("", f"Invalid namespace '{ns}'\n", 255)
    if verb == "get" and key is not None and value is None:
        v = state["settings"][ns].get(key)
        return ok(("null" if v is None else v) + "\n")
    if verb == "put" and value is not None:
        if ns == "global" and key == "zen_mode":
            # Android silently ignores a shell write to zen_mode (read-state.sh).
            return ok("", True)
        state["settings"][ns][key] = value
        return ok("", True)
    if verb == "delete" and key is not None:
        state["settings"][ns].pop(key, None)
        return ok("Deleted 1 rows\n", True)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["settings"] + args})
    return Result("", "usage\n", 255)


def cmd(args):
    if not args:
        return Result("", "", 255)
    svc, rest = args[0], args[1:]
    if svc == "uimode" and rest[:1] == ["night"]:
        if len(rest) == 1:
            return ok(f"Night mode: {state['night']}\n")
        if rest[1] in ("yes", "no"):
            state["night"] = rest[1]
            return ok(f"Night mode: {state['night']}\n", True)
        return Result("", "Error: mode must be 'yes', 'no', or 'auto'\n", 255)
    if svc == "role":
        rest2, user = strip_user(rest)
        if not rest2:
            return Result("", "", 255)
        if rest2[0] == "get-role-holders" and len(rest2) == 2 and rest2[1] in ROLE_IDS:
            h = state["roles"].get(rest2[1])
            return ok(f"{h}\n" if h else "")
        if rest2[0] == "add-role-holder" and len(rest2) >= 3 and rest2[1] in ROLE_IDS:
            name = rest2[2]
            if not installed(name):
                return Result("", f"Error: package {name} not found\n", 255)
            state["roles"][rest2[1]] = name  # these roles are exclusive
            return ok("", True)
    if svc == "locale":
        rest2, user = strip_user(rest)
        if rest2[:1] == ["get-app-locales"] and len(rest2) == 2:
            p = pkg(rest2[1])
            if p is None:
                return java_exception("get-app-locales", f"java.lang.IllegalArgumentException: Unknown package name {rest2[1]}")
            return ok(f"Locales for {rest2[1]} for user 0 are [{','.join(p['locales'])}]\n")
        if rest2[:1] == ["set-app-locales"] and len(rest2) == 4 and rest2[2] == "--locales":
            p = pkg(rest2[1])
            if p is None:
                return java_exception("set-app-locales", f"java.lang.IllegalArgumentException: Unknown package name {rest2[1]}")
            p["locales"] = [x for x in rest2[3].split(",") if x]
            return ok("", True)
    if svc == "netpolicy":
        if rest == ["get", "restrict-background"]:
            return ok(f"Restrict background status: {'enabled' if state['data_saver'] else 'disabled'}\n")
        if rest[:2] == ["set", "restrict-background"] and len(rest) == 3 and rest[2] in ("true", "false"):
            state["data_saver"] = rest[2] == "true"
            return ok("", True)
    if svc == "notification":
        if rest == ["help"]:
            return ok("Notification manager (notification) commands:\n  help\n  set_dnd [on|none (same)|priority|alarms|all|off (same)]\n  allow_dnd PACKAGE\n")
        if rest[:1] == ["set_dnd"] and len(rest) == 2:
            arg = {"on": "none", "all": "off"}.get(rest[1], rest[1])
            if arg not in DND_ARG_TO_ZEN:
                return Result("", "Unknown mode\n", 255)
            state["settings"]["global"]["zen_mode"] = DND_ARG_TO_ZEN[arg]
            return ok("", True)
    if svc == "deviceidle" and rest[:1] == ["whitelist"]:
        if len(rest) == 1:
            out = [f"system,{p},1000" for p in state["idle_system"]]
            out += [f"user,{p},10{abs(hash(p)) % 1000:03d}" for p in state["idle_user"] if installed(p)]
            return ok(lines(out))
        changed = False
        out = []
        for spec in rest[1:]:
            op, name = spec[:1], spec[1:]
            if op == "+":
                if not installed(name):
                    out.append(f"Package not found: {name}")
                    continue
                if name not in state["idle_user"]:
                    state["idle_user"].append(name)
                    changed = True
                out.append(f"Added: {name}")
            elif op == "-":
                if name in state["idle_user"]:
                    state["idle_user"].remove(name)
                    changed = True
                out.append(f"Removed: {name}")
        return ok(lines(out), True)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["cmd"] + args})
    return Result("", f"cmd: Can't find service: {svc}\n", 255)


def appops(args):
    rest, user = strip_user(args)
    if bad_user(user):
        return Result("", f"Error: user {user} not found\n", 255)
    if rest[:1] == ["get"] and len(rest) == 3:
        p = pkg(rest[1])
        if p is None:
            return Result("", f"Error: Unknown package: {rest[1]}\n", 255)
        mode = p["appops"].get(rest[2])
        if mode is None or mode == "default":
            return ok("No operations.\n")
        return ok(f"{rest[2]}: {mode}; time=+1h2m3s ago\n")
    if rest[:1] == ["set"] and len(rest) == 4:
        p = pkg(rest[1])
        if p is None:
            return Result("", f"Error: Unknown package: {rest[1]}\n", 255)
        if rest[3] not in APPOP_MODES:
            return Result("", f"Error: Mode {rest[3]} is not valid\n", 255)
        p["appops"][rest[2]] = rest[3]
        return ok("", True)
    if rest == ["write-settings"]:
        return ok("Current settings written.\n", True)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["appops"] + args})
    return Result("", "usage\n", 255)


def ime(args):
    rest, user = strip_user(args)
    if rest == ["list", "-s"]:
        return ok(lines(state["ime_enabled"]))
    if len(rest) == 2 and rest[0] in ("enable", "disable", "set"):
        comp = rest[1]
        owner = pkg(comp.split("/")[0])
        known = owner is not None and comp in owner.get("imes", [])
        if not known:
            return ok(f"Unknown input method {comp} cannot be {rest[0]}d for user #0\n")
        secure = state["settings"]["secure"]
        if rest[0] == "enable":
            if comp not in state["ime_enabled"]:
                state["ime_enabled"].append(comp)
            return ok(f"Input method {comp}: now enabled for user #0\n", True)
        if rest[0] == "disable":
            if comp in state["ime_enabled"]:
                state["ime_enabled"].remove(comp)
            if secure.get("default_input_method") == comp:
                # The system picks another enabled IME as the default.
                if state["ime_enabled"]:
                    secure["default_input_method"] = state["ime_enabled"][0]
                else:
                    secure.pop("default_input_method", None)
            return ok(f"Input method {comp}: now disabled for user #0\n", True)
        if comp not in state["ime_enabled"]:
            return ok(f"Input method {comp} is not enabled for user #0\n")
        secure["default_input_method"] = comp
        return ok(f"Input method {comp} selected for user #0\n", True)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["ime"] + args})
    return Result("", "usage\n", 255)


def dumpsys(args):
    if len(args) == 2 and args[0] == "package":
        return ok(dumpsys_package(args[1]))
    if args == ["window", "policy"]:
        return ok(f"WINDOW MANAGER POLICY STATE (dumpsys window policy)\n    KeyguardServiceDelegate\n      showing={'true' if state['keyguard'] else 'false'}\n")
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": ["dumpsys"] + args})
    return ok("")


def am(args):
    rest, user = strip_user(args)
    if rest[:1] == ["start-activity"]:
        return ok("Starting: Intent { act=android.intent.action.VIEW }\n")
    return Result("", "usage\n", 255)


SHELL = {
    "getprop": sh_getprop,
    "pm": pm,
    "settings": settings,
    "cmd": cmd,
    "appops": appops,
    "ime": ime,
    "dumpsys": dumpsys,
    "am": am,
}

READ_ONLY_PM = {"list", "path", "get-app-links"}


def is_mutating(argv: list[str]) -> bool:
    """Classify a command independently of what it did, for the plan
    read-only check: a mutating verb counts even if it failed."""
    if not argv:
        return False
    if argv[0] in ("install", "uninstall"):
        return True
    if argv[0] != "shell":
        return False
    try:
        words = shlex.split(argv[1]) if len(argv) == 2 else argv[1:]
    except ValueError:
        return False
    if not words:
        return False
    c = words[0]
    if c == "pm":
        return len(words) > 1 and words[1] not in READ_ONLY_PM
    if c == "settings":
        return "put" in words or "delete" in words
    if c == "cmd":
        if words[1:3] == ["uimode", "night"]:
            return len(words) > 3
        if len(words) > 1 and words[1] == "role":
            return "add-role-holder" in words or "remove-role-holder" in words
        if len(words) > 2 and words[1] == "locale":
            return words[2] == "set-app-locales"
        if len(words) > 2 and words[1] == "netpolicy":
            return words[2] == "set"
        if len(words) > 2 and words[1] == "notification":
            return words[2] == "set_dnd"
        if len(words) > 2 and words[1] == "deviceidle":
            return len(words) > 3
        return False
    if c == "appops":
        return len(words) > 1 and words[1] in ("set", "write-settings", "reset")
    if c == "ime":
        return len(words) > 1 and words[1] in ("enable", "disable", "set", "reset")
    if c == "am":
        return False
    return False


def handle_adb(req: dict) -> Result:
    serial = req.get("serial")
    argv = req.get("argv", [])
    if serial != SERIAL:
        return Result("", f"adb: device '{serial}' not found\n", 1)
    if not argv:
        return Result("", "adb: usage\n", 1)
    if argv[0] == "shell":
        if len(argv) == 1:
            return Result("", "interactive shell not supported\n", 1)
        remote = " ".join(argv[1:])  # adb joins arguments with spaces
        try:
            words = shlex.split(remote, posix=True)
        except ValueError as e:
            return Result("", f"/system/bin/sh: syntax error: {e}\n", 1)
        reachable("the simulated device runs an adb shell command", None)
        return shell(words)
    if argv[0] == "install":
        apk = req.get("apk")
        if apk is None:
            return Result("", "adb: failed to stat APK\n", 1)
        return install(apk, argv[1:-1])
    if argv[0] == "uninstall":
        return uninstall(argv[1:])
    if argv[0] == "pull":
        return Result("", "adb: error: pull not modeled\n", 1)
    unreachable("the simulated device never receives an unmodeled shell command", {"argv": argv})
    return Result("", f"adb: unknown command {argv[0]}\n", 1)


# ---------------------------------------------------------------- drift


def drift(req: dict) -> dict:
    """A person, Play Store or the OS acting on the phone, outside nix-android.
    Idempotent by request id: the driver retries over a faulty network."""
    rid = req.get("id")
    if rid in applied_drift:
        return {"ok": True, "dup": True}
    op = req["op"]
    p = pkg(req.get("package", "")) if req.get("package") else None
    if op == "install":
        apk = req["apk"]
        cur = pkg(apk["package"])
        if cur is None:
            install(apk, ["-r"])
            np = pkg(apk["package"])
            np["installer"] = req.get("installer")
            np["third_party"] = req.get("third_party", True)
        elif cur["version"] < apk["versionCode"]:
            # Play/an on-device store updates the app; it becomes its installer.
            install(apk, ["-r"])
            pkg(apk["package"])["installer"] = req.get("installer")
    elif op == "uninstall" and p is not None:
        uninstall_pkg(req["package"])
    elif op == "setting":
        if req["value"] is None:
            state["settings"][req["ns"]].pop(req["key"], None)
        else:
            state["settings"][req["ns"]][req["key"]] = req["value"]
    elif op == "night":
        state["night"] = req["value"]
    elif op == "data_saver":
        state["data_saver"] = req["value"]
    elif op == "zen":
        state["settings"]["global"]["zen_mode"] = req["value"]
    elif op == "role":
        if req["value"] is None or installed(req["value"]):
            state["roles"][req["role"]] = req["value"]
    elif op == "grant" and p is not None and req["perm"] in p["runtime"]:
        p["runtime"][req["perm"]]["granted"] = req["value"]
        if req.get("user_set"):
            p["runtime"][req["perm"]]["flags"] = sorted(set(p["runtime"][req["perm"]]["flags"]) | {"user-set"})
    elif op == "flags" and p is not None and req["perm"] in p["runtime"]:
        p["runtime"][req["perm"]]["flags"] = sorted(set(req["value"]))
    elif op == "appop" and p is not None:
        p["appops"][req["opname"]] = req["value"]
    elif op == "enabled" and p is not None:
        p["disabled"] = not req["value"]
    elif op == "suspended" and p is not None:
        p["suspended"] = req["value"]
    elif op == "locales" and p is not None:
        p["locales"] = req["value"]
    elif op == "ime_enabled":
        comp = req["component"]
        owner = pkg(comp.split("/")[0])
        if req["value"] and owner and comp in owner["imes"] and comp not in state["ime_enabled"]:
            state["ime_enabled"].append(comp)
        if not req["value"] and comp in state["ime_enabled"]:
            state["ime_enabled"].remove(comp)
            if state["settings"]["secure"].get("default_input_method") == comp:
                state["settings"]["secure"].pop("default_input_method", None)
    elif op == "ime_default":
        if req["value"] in state["ime_enabled"]:
            state["settings"]["secure"]["default_input_method"] = req["value"]
    elif op == "links_allowed" and p is not None:
        p["links_allowed"] = req["value"]
    elif op == "link_select" and p is not None and req["domain"] in p["domains"]:
        sel = set(p["links_selected"])
        if req["value"]:
            for other_name, other in state["packages"].items():
                if other_name != req["package"]:
                    other["links_selected"] = [x for x in other["links_selected"] if x != req["domain"]]
            sel.add(req["domain"])
        else:
            sel.discard(req["domain"])
        p["links_selected"] = sorted(sel)
    elif op == "idle":
        name = req["package"]
        if req["value"] and installed(name) and name not in state["idle_user"]:
            state["idle_user"].append(name)
        if not req["value"] and name in state["idle_user"]:
            state["idle_user"].remove(name)
    elif op == "ota":
        state["props"]["ro.build.version.incremental"] = str(int(state["props"]["ro.build.version.incremental"]) + 1)
        state["props"]["ro.build.fingerprint"] = state["props"]["ro.build.fingerprint"].rsplit("/", 2)[0] + f"/{state['props']['ro.build.version.incremental']}:userdebug/dev-keys"
    elif op == "keyguard":
        state["keyguard"] = req["value"]
    applied_drift.add(rid)
    persist()
    return {"ok": True}


# ---------------------------------------------------------------- server


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet: the driver logs what matters
        pass

    def reply(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/ready":
            return self.reply({"ok": True, "boot": state.get("boot", 0)})
        if u.path == "/state":
            with lock:
                return self.reply(state)
        if u.path == "/log":
            inv = parse_qs(u.query).get("inv", [""])[0]
            out = []
            with lock:
                if os.path.exists(LOG_PATH):
                    with open(LOG_PATH) as f:
                        for line in f:
                            try:
                                e = json.loads(line)
                            except json.JSONDecodeError:
                                continue  # a torn last line after a kill
                            if e.get("inv") == inv:
                                out.append(e)
            return self.reply(out)
        self.reply({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        req = self.body()
        with lock:
            if u.path == "/adb":
                res = handle_adb(req)
                mut = is_mutating(req.get("argv", []))
                if res.write:
                    persist()
                log_cmd(
                    {
                        "inv": req.get("inv"),
                        "argv": req.get("argv"),
                        "apk": (req.get("apk") or {}).get("package"),
                        "apk_version": (req.get("apk") or {}).get("versionCode"),
                        "rc": res.rc,
                        "mutating": mut,
                        "boot": state.get("boot", 0),
                    }
                )
                return self.reply({"stdout": res.stdout, "stderr": res.stderr, "rc": res.rc})
            if u.path == "/admin/reset":
                global applied_drift
                new = empty_state()
                new.update(req["state"])
                new["boot"] = state.get("boot", 0)
                state.clear()
                state.update(new)
                applied_drift = set()
                persist()
                return self.reply({"ok": True})
            if u.path == "/admin/drift":
                return self.reply(drift(req))
        self.reply({"error": "not found"}, 404)


def main():
    os.makedirs(DATA, exist_ok=True)
    load()
    srv = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "5037"))), Handler)
    srv.daemon_threads = True
    print(f"devicesim: serving {SERIAL} on :{srv.server_address[1]}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
