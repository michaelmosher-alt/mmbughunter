"""The fixed app universe of the workload: which packages exist, and what each
APK version requests. Deterministic, so it is the same in every timeline;
the driver draws which of them are installed, declared and at what version.
"""

from __future__ import annotations

import json
import os

APK_DIR = os.environ.get("APK_DIR", "/work/apks")

RUNTIME_PERMS = [
    "android.permission.CAMERA",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.READ_CONTACTS",
    "android.permission.ACCESS_FINE_LOCATION",
]
INSTALL_GRANTED = "android.permission.INTERNET"
INSTALL_DENIED = "android.permission.WRITE_SECURE_SETTINGS"
ALL_PERMS = RUNTIME_PERMS + [INSTALL_GRANTED, INSTALL_DENIED]
WRITABLE_FLAGS = ["revoke-when-requested", "revoked-compat", "user-fixed", "user-set"]

FDROID = "org.fdroid.fdroid"
VENDING = "com.android.vending"

# Third-party apps a config can manage. Index i fixes each app's traits.
APPS = [
    "org.example.notes",
    "org.example.mail",
    "org.example.maps",
    "org.example.chat",
    "org.example.keyboard",
    "org.example.browser",
    "com.vendor.camera",
    FDROID,
]
# System packages: always present, never third-party.
SYSTEM = [VENDING, "com.google.android.gms", "com.android.dialer", "com.android.inputmethod.latin"]
VERSIONS = [1, 2, 3, 4]


def imes(name: str) -> list[str]:
    if name in ("org.example.keyboard", "org.example.chat"):
        return [f"{name}/.Ime"]
    if name == "com.android.inputmethod.latin":
        return [f"{name}/.LatinIME"]
    return []


def domains(name: str) -> list[str]:
    if name in SYSTEM or name == FDROID:
        return []
    short = name.split(".")[-1]
    return [f"{short}.example.com", f"www.{short}.example.com"]


def runtime_perms(name: str, version: int) -> list[str]:
    """Each app requests a fixed pair of runtime permissions; version 3 adds a
    third and version 4 drops the first, so upgrades change what is requested."""
    i = (APPS + SYSTEM).index(name)
    base = [RUNTIME_PERMS[i % 4], RUNTIME_PERMS[(i + 1) % 4]]
    if version >= 3:
        base.append(RUNTIME_PERMS[(i + 2) % 4])
    if version >= 4:
        base = base[1:]
    return base


def install_perms(name: str, version: int) -> dict[str, bool]:
    i = (APPS + SYSTEM).index(name)
    out = {INSTALL_GRANTED: True}
    if i % 3 == 0:
        out[INSTALL_DENIED] = False
    return out


def apk(name: str, version: int) -> dict:
    return {
        "package": name,
        "versionCode": version,
        "runtime": runtime_perms(name, version),
        "install": install_perms(name, version),
        "domains": domains(name),
        "imes": imes(name),
        "signer": "a",
    }


def apk_path(name: str, version: int) -> str:
    return os.path.join(APK_DIR, f"{name}-{version}.apk")


def write_apks() -> None:
    os.makedirs(APK_DIR, exist_ok=True)
    for name in APPS:
        for v in VERSIONS:
            with open(apk_path(name, v), "w") as f:
                json.dump(apk(name, v), f)


def all_imes() -> list[str]:
    return [c for n in APPS + SYSTEM for c in imes(n)]
