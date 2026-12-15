"""What a manifest promises about the device, judged against the simulated
device's ground-truth state. Mirrors docs/USING.md and docs/LIMITS.md: pins are
floors, presence apps are presence assertions, settings/permissions/... are
exact for the declared keys only.
"""

from __future__ import annotations

ZEN = {None: "off", "0": "off", "1": "priority", "2": "total", "3": "alarms"}
ROLE_IDS = {
    "browser": "android.app.role.BROWSER",
    "sms": "android.app.role.SMS",
    "dialer": "android.app.role.DIALER",
    "home": "android.app.role.HOME",
}
WRITABLE = {"revoke-when-requested", "revoked-compat", "user-fixed", "user-set"}


def referenced(m: dict) -> set[str]:
    """Packages the engine treats as referenced declarations (converge.sh)."""
    a = m["android"]
    out = set(a["suspended"]) | set(a["unsuspended"]) | set(a["deviceidleExempt"])
    out |= set(a["roles"].values()) | set(a["permissions"]) | set(a["appOps"])
    out |= set(a["locales"]) | set(a["appLinks"])
    ime = a["inputMethod"]
    comps = ime["enabled"] + ime["disabled"] + ([ime["default"]] if ime["default"] else [])
    out |= {c.split("/")[0] for c in comps}
    return out


def declared(m: dict, include_unexempt: bool = True) -> set[str]:
    """Every package the manifest names. docs/USING.md: role, permission,
    suspension, battery-exemption, app-op, locale, app-link and IME references
    are declarations, and cleanup must preserve them."""
    apps = m["apps"]
    out = {x["package"] for x in apps["managed"]} | set(apps["attended"]) | set(apps["play"])
    out |= {x["installer"] for x in apps["managed"] if x.get("installer")}
    out |= set(m["android"]["disabled"]) | referenced(m)
    if include_unexempt:
        out |= set(m["android"].get("deviceidleUnexempt", []))
    return out


def missing_presence(m: dict, s: dict) -> list[str]:
    pk = s["packages"]
    return [p for p in m["apps"]["attended"] + m["apps"]["play"] if p not in pk]


def unmet(m: dict, s: dict) -> list[str]:
    """Every declaration the device state does not satisfy."""
    out: list[str] = []
    pk = s["packages"]
    a = m["android"]
    apps = m["apps"]
    for x in apps["managed"]:
        p = pk.get(x["package"])
        if p is None:
            out.append(f"managed {x['package']} missing")
        elif p["version"] < x["versionCode"]:
            out.append(f"managed {x['package']} below floor {p['version']}<{x['versionCode']}")
        elif (
            apps.get("reown")
            and x.get("installer")
            and x["installer"] in pk
            and p["version"] == x["versionCode"]
            and p.get("installer") != x["installer"]
        ):
            out.append(f"managed {x['package']} installer {p.get('installer')} != {x['installer']}")
    for name in missing_presence(m, s):
        out.append(f"presence {name} missing")
    if apps["cleanup"] == "uninstall":
        keep = declared(m, include_unexempt=False)
        for name, p in pk.items():
            if p["third_party"] and name not in keep:
                out.append(f"undeclared {name} still installed")
    for ns in ("global", "secure", "system"):
        for k, v in a["settings"][ns].items():
            if s["settings"][ns].get(k) != v:
                out.append(f"setting {ns}/{k} = {s['settings'][ns].get(k)!r} != {v!r}")
    if a["darkMode"] is not None:
        want = "yes" if a["darkMode"] else "no"
        if s["night"] != want:
            out.append(f"darkmode {s['night']} != {want}")
    for role, want in a["roles"].items():
        if s["roles"].get(ROLE_IDS[role]) != want:
            out.append(f"role {role} {s['roles'].get(ROLE_IDS[role])} != {want}")
    for name in a["disabled"]:
        if name in pk and not pk[name]["disabled"]:
            out.append(f"disabled {name} is enabled")
    for name, decl in a["permissions"].items():
        p = pk.get(name)
        if p is None:
            out.append(f"permissions target {name} missing")
            continue
        for perm in decl["grant"]:
            rt = p["runtime"].get(perm)
            if not ((rt and rt["granted"]) or p["install_perms"].get(perm) is True):
                out.append(f"grant {name} {perm} not granted")
        for perm in decl["revoke"]:
            rt = p["runtime"].get(perm)
            if rt and rt["granted"]:
                out.append(f"revoke {name} {perm} still granted")
        for perm, flags in decl["flags"].items():
            rt = p["runtime"].get(perm)
            have = set(rt["flags"]) & WRITABLE if rt else set()
            if rt and have != set(flags):
                out.append(f"permflag {name} {perm} {sorted(have)} != {sorted(flags)}")
    for name, ops in a["appOps"].items():
        p = pk.get(name)
        for op, want in ops.items():
            cur = (p["appops"].get(op) or "default") if p else "absent"
            if cur != want:
                out.append(f"appop {name} {op} {cur} != {want}")
    for name in a["suspended"]:
        if name in pk and not pk[name]["suspended"]:
            out.append(f"suspend {name} not suspended")
        if name not in pk:
            out.append(f"suspend target {name} missing")
    for name in a["unsuspended"]:
        if name in pk and pk[name]["suspended"]:
            out.append(f"unsuspend {name} still suspended")
    for name, want in a["locales"].items():
        cur = pk[name]["locales"] if name in pk else None
        if cur != want:
            out.append(f"locales {name} {cur} != {want}")
    ime = a["inputMethod"]
    for c in ime["enabled"]:
        if c not in s["ime_enabled"]:
            out.append(f"ime {c} not enabled")
    for c in ime["disabled"]:
        if c in s["ime_enabled"]:
            out.append(f"ime {c} still enabled")
    if ime["default"] is not None and s["settings"]["secure"].get("default_input_method") != ime["default"]:
        out.append(f"ime default {s['settings']['secure'].get('default_input_method')} != {ime['default']}")
    if a["dataSaver"]["enabled"] is not None and s["data_saver"] != a["dataSaver"]["enabled"]:
        out.append(f"datasaver {s['data_saver']} != {a['dataSaver']['enabled']}")
    dnd = a.get("doNotDisturb", {}).get("mode")
    if dnd is not None and ZEN.get(s["settings"]["global"].get("zen_mode")) != dnd:
        out.append(f"dnd {s['settings']['global'].get('zen_mode')} != {dnd}")
    for name, decl in a["appLinks"].items():
        p = pk.get(name)
        if p is None:
            out.append(f"applinks target {name} missing")
            continue
        if decl["allowed"] is not None and p["links_allowed"] != decl["allowed"]:
            out.append(f"link-ok {name} {p['links_allowed']} != {decl['allowed']}")
        for d in decl["selected"]:
            if d not in p["links_selected"]:
                out.append(f"link+ {name} {d} not selected")
        for d in decl["unselected"]:
            if d in p["links_selected"]:
                out.append(f"link- {name} {d} still selected")
    for name in a["deviceidleExempt"]:
        if name not in s["idle_system"] and not (name in s["idle_user"] and name in pk):
            out.append(f"idle-ok {name} not exempt")
    for name in a.get("deviceidleUnexempt", []):
        if name in s["idle_user"] and name in pk:
            out.append(f"idle-no {name} still exempt")
    return out
