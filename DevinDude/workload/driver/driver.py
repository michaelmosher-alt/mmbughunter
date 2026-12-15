"""Antithesis driver for nix-android's convergence engine.

The system under test is nix-android's controller side: engine/converge.sh
(plan, switch), engine/generations.sh (the generation ledger),
scripts/bootstrap.sh and scripts/assist-play.sh, run unmodified as
subprocesses. They reach a simulated phone (the `device` container) through a
fake adb, so Antithesis faults the controller-to-phone link and reboots the
phone, while the driver changes the phone behind nix-android's back the way a
person, Play Store or an OTA would.

Each rule draws one action from hegel: edit the config (a new manifest),
plan, switch (sometimes killed partway, like Ctrl-C or a laptop sleeping),
status, bootstrap, or drift. Each engine run is judged against the device's
ground truth and against the guarantees in docs/USING.md.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid

import hegel
from hegel import generators as gs
from antithesis.assertions import always, reachable, sometimes, unreachable
from antithesis.lifecycle import setup_complete

import catalog as C
import oracle

SUT = os.environ.get("NIX_ANDROID_SRC", "/sut")
BASH = os.environ.get("NIX_ANDROID_BASH", "/bin/bash")
WORK = os.environ.get("WORK", "/work")
STATE_HOME = os.path.join(WORK, "xdg")
DEVICE_HOST = os.environ.get("DEVICE_HOST", "device")
DEVICE_PORT = int(os.environ.get("DEVICE_PORT", "5037"))
SERIAL = os.environ.get("DEVICE_SERIAL", "emulator-5554")
ENGINE_TIMEOUT = float(os.environ.get("ENGINE_TIMEOUT", "120"))
LOCAL = bool(os.environ.get("ANTITHESIS_SDK_LOCAL_OUTPUT"))

CONTRACT = {0, 1, 2, 3, 4}
SETTING_KEYS = {
    "global": ["nx_global_flag", "wifi_sleep_policy", "private_dns_mode"],
    "secure": ["nx_secure_note", "accessibility_enabled"],
    "system": ["screen_off_timeout", "nx_system_label"],
}
# Values a raw-settings declaration may carry (validate-manifest.jq): any
# non-empty string without NUL/CR/LF/US, other than "null". Include shell
# metacharacters, quotes and edge whitespace: adb joins arguments with spaces
# and the device shell re-parses them.
SETTING_VALUES = [
    "1", "0", "60000", "hostname", "a b", "it's", "$HOME", "x;reboot", "`id`",
    "*", "-1", " lead", "trail ", "a\\b", "été", "tab\there", '"q"', "a'b'c",
]
LOCALES = [[], ["en-US"], ["fr-FR"], ["en-US", "fr-FR"], ["de-DE", "en-GB"]]
APPOPS = ["RUN_IN_BACKGROUND", "VIBRATE"]
APPOP_MODES = ["allow", "ignore", "deny", "default", "foreground"]


def log(msg: str) -> None:
    print(f"[driver {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- device API


def http_json(method: str, path: str, body=None, timeout: float = 5.0):
    conn = http.client.HTTPConnection(DEVICE_HOST, DEVICE_PORT, timeout=timeout)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            raise OSError(f"http {resp.status}")
        return json.loads(data)
    finally:
        conn.close()


def device_call(method: str, path: str, body=None, attempts: int = 3):
    """Retry a little; None when the device stays unreachable."""
    for i in range(attempts):
        try:
            return http_json(method, path, body)
        except (OSError, http.client.HTTPException, ValueError):
            time.sleep(0.2 * (i + 1))
    return None


def wait_device(deadline: float | None = None) -> bool:
    last = None
    while deadline is None or time.time() < deadline:
        try:
            http_json("GET", "/ready", timeout=2)
            return True
        except Exception as e:  # noqa: BLE001
            why = type(e).__name__
            if why != last:
                log(f"waiting for device: {why}")
                last = why
            time.sleep(0.5)
    return False


# ---------------------------------------------------------------- engine runs


class Run:
    def __init__(self, kind, rc, out, err, inv, faults, killed, cmds, elapsed):
        self.kind = kind
        self.rc = rc
        self.out = out
        self.err = err
        self.inv = inv
        self.faults = faults
        self.killed = killed
        self.cmds = cmds  # device log entries for this invocation, or None
        self.elapsed = elapsed

    @property
    def writes(self):
        return [c for c in (self.cmds or []) if c.get("mutating")]

    def plan_lines(self):
        return [l for l in self.out.splitlines() if l and not l.startswith(("installing ", "re-owning ", "uninstalling ", "✓", "-- plan only", "== phase", "recorded generation"))]

    def details(self, **extra):
        d = {
            "kind": self.kind,
            "rc": self.rc,
            "inv": self.inv,
            "killed": self.killed,
            "faults": self.faults[:5],
            "stdout": self.out[-3000:],
            "stderr": self.err[-3000:],
            "writes": [c["argv"] for c in self.writes][:40],
        }
        d.update(extra)
        return d


def run_engine(kind: str, args: list[str], kill_after: float | None = None, kill_on_stage: bool = False, env_extra=None, kill_on_commit: bool = False) -> Run:
    inv = f"{kind}-{uuid.uuid4().hex[:12]}"
    faults_path = os.path.join(WORK, "faults", inv)
    os.makedirs(os.path.dirname(faults_path), exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "NIX_ANDROID_ADB": "/usr/local/bin/adb",
            "NIX_ANDROID_SRC": SUT,
            "NIX_ANDROID_BASH": BASH,
            "XDG_STATE_HOME": STATE_HOME,
            "NA_INV": inv,
            "NA_FAULTS": faults_path,
            "NIX_ANDROID_ASSIST_TIMEOUT_SECONDS": "4",
            "NIX_ANDROID_ASSIST_POLL_SECONDS": "1",
        }
    )
    if env_extra:
        env.update(env_extra)
    start = time.time()
    proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    killed = None
    if kill_on_commit:
        kill_on_stage = True
    if kill_after is not None or kill_on_stage:
        def killer():
            nonlocal killed
            deadline = time.time() + (kill_after if kill_after is not None else ENGINE_TIMEOUT)
            gens = os.path.join(STATE_HOME, "nix-android")
            while proc.poll() is None and time.time() < deadline:
                if kill_on_stage and (committed_unlogged(gens) if kill_on_commit else staged(gens)):
                    break
                time.sleep(0.001 if kill_on_stage else 0.01)
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    killed = "stage" if kill_on_stage and time.time() < deadline else "timer"
                except ProcessLookupError:
                    pass
        t = threading.Thread(target=killer, daemon=True)
        t.start()
    try:
        out, err = proc.communicate(timeout=ENGINE_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        killed = "timeout"
    if kill_after is not None or kill_on_stage:
        t.join()
    elapsed = time.time() - start
    faults = []
    if os.path.exists(faults_path):
        with open(faults_path) as f:
            faults = f.read().splitlines()
    cmds = device_call("GET", f"/log?inv={inv}", attempts=8)
    if proc.returncode not in (0, 3) and killed is None:
        tail = " | ".join(err.strip().splitlines()[-2:])
        log(f"{kind} {inv} rc={proc.returncode} stderr: {tail}")
    return Run(kind, proc.returncode, out, err, inv, faults, killed, cmds, elapsed)


def committed_unlogged(gens_root: str) -> bool:
    """A generation manifest N.json exists whose ledger line is not written
    yet: the window between record_generation's ln and its mv."""
    try:
        for name in os.listdir(gens_root):
            g = os.path.join(gens_root, name, "generations")
            if not os.path.isdir(g):
                continue
            logged = {e.get("generation") for e in ledger(name)}
            for f in os.listdir(g):
                if f.endswith(".json") and f[:-5].isdigit() and int(f[:-5]) not in logged:
                    return True
    except OSError:
        pass
    return False


def staged(gens_root: str) -> bool:
    try:
        for name in os.listdir(gens_root):
            g = os.path.join(gens_root, name, "generations")
            if os.path.isdir(g) and any(f.startswith(".generation-") for f in os.listdir(g)):
                return True
    except OSError:
        pass
    return False


def converge(manifest_path: str, *extra) -> list[str]:
    return [BASH, os.path.join(SUT, "engine/converge.sh"), manifest_path, "--serial", SERIAL, *extra]


# ---------------------------------------------------------------- ledger


def ledger(name: str) -> list[dict]:
    path = os.path.join(STATE_HOME, "nix-android", name, "log.jsonl")
    if not os.path.exists(path):
        return []
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    out.append({"corrupt": line})
    return out


# ---------------------------------------------------------------- manifests


def draw_manifest(tc, s: dict | None, n: int) -> dict:
    """A config the user might write, within the manifest schema the engine
    validates (engine/validate-manifest.jq) and what modules/options.nix
    can produce."""
    version = tc.draw(gs.sampled_from([6, 6, 6, 5, 4, 3]))
    installed = set(s["packages"]) if s else set()
    apps = list(C.APPS)
    k = tc.draw(gs.integers(min_value=0, max_value=5))
    managed_names = tc.draw(gs.lists(gs.sampled_from(apps), min_size=0, max_size=k, unique=True))
    managed = []
    for name in managed_names:
        entry = {"package": name, "versionCode": tc.draw(gs.sampled_from(C.VERSIONS)), "apk": C.apk_path(name, 0)}
        entry["apk"] = C.apk_path(name, entry["versionCode"])
        if version >= 5:
            entry["installer"] = tc.draw(gs.sampled_from([None, None, C.FDROID] + [m for m in managed_names if m != name][:1]))
            if entry["installer"] == name:
                entry["installer"] = None
        managed.append(entry)
    rest = [a for a in apps if a not in managed_names]
    presence_pool = rest + ["com.google.android.gms", C.VENDING]
    attended = tc.draw(gs.lists(gs.sampled_from(presence_pool), max_size=2, unique=True))
    play = tc.draw(gs.lists(gs.sampled_from([p for p in rest if p not in attended]), max_size=2, unique=True)) if rest else []
    cleanup = tc.draw(gs.sampled_from(["none", "none", "report", "uninstall"]))
    apps_obj = {"managed": managed, "attended": attended, "play": play, "cleanup": cleanup}
    if version >= 5:
        apps_obj["reown"] = tc.draw(gs.booleans())

    # Referenced packages are mostly ones that exist or are declared, so most
    # plans get past the missing-reference preflight.
    # A clean config references only packages it declares or the system
    # ships, and permissions the declared version requests; the rest probe
    # the engine's preflights with stale or impossible references.
    clean = tc.draw(gs.weighted_booleans(0.8))
    any_pkg = sorted(set(C.APPS) | set(C.SYSTEM))
    if clean:
        known = sorted(set(managed_names) | set(attended) | set(play) | set(C.SYSTEM))
    else:
        known = sorted(installed | set(managed_names) | set(attended) | set(play) | set(C.SYSTEM))
    locked = {x["package"]: x["versionCode"] for x in managed}

    def version_of(name):
        if name in locked:
            return max(locked[name], s["packages"][name]["version"]) if s and name in s["packages"] else locked[name]
        if s and name in s["packages"]:
            return s["packages"][name]["version"]
        return 1

    def ref():
        return tc.draw(gs.sampled_from(any_pkg if (not clean and tc.draw(gs.weighted_booleans(0.08))) else known))

    settings = {"global": {}, "secure": {}, "system": {}}
    for ns, keys in SETTING_KEYS.items():
        for key in keys:
            if tc.draw(gs.weighted_booleans(0.3)):
                settings[ns][key] = tc.draw(gs.sampled_from(SETTING_VALUES))
    roles = {}
    for role in tc.draw(gs.lists(gs.sampled_from(["browser", "sms", "dialer", "home"]), max_size=2, unique=True)):
        roles[role] = ref()
    disabled = tc.draw(gs.lists(gs.sampled_from(any_pkg), max_size=2, unique=True))
    tc.note(f"clean config: {clean}")
    susp_pool = tc.draw(gs.lists(gs.sampled_from(known), max_size=3, unique=True))
    split = tc.draw(gs.integers(min_value=0, max_value=len(susp_pool)))
    suspended, unsuspended = susp_pool[:split], susp_pool[split:]
    permissions = {}
    for name in tc.draw(gs.lists(gs.sampled_from(known), max_size=3, unique=True)):
        # Mostly permissions the app can request; sometimes one it does not.
        if clean:
            pool = C.runtime_perms(name, version_of(name)) + [C.INSTALL_GRANTED]
        else:
            pool = C.ALL_PERMS if tc.draw(gs.weighted_booleans(0.3)) else C.runtime_perms(name, 1) + C.runtime_perms(name, 4) + [C.INSTALL_GRANTED]
        pool = sorted(set(pool))
        chosen = tc.draw(gs.lists(gs.sampled_from(pool), max_size=3, unique=True))
        cut = tc.draw(gs.integers(min_value=0, max_value=len(chosen)))
        flags = {}
        for perm in tc.draw(gs.lists(gs.sampled_from(sorted(set(C.RUNTIME_PERMS) & set(pool)) or ([] if clean else C.RUNTIME_PERMS)), max_size=1 if (set(C.RUNTIME_PERMS) & set(pool)) or not clean else 0, unique=True)):
            flags[perm] = sorted(tc.draw(gs.lists(gs.sampled_from(C.WRITABLE_FLAGS), max_size=2, unique=True)))
        revoke = [x for x in chosen[cut:] if not clean or x in C.RUNTIME_PERMS]
        permissions[name] = {"grant": chosen[:cut], "revoke": revoke, "flags": flags}
    appops = {}
    for name in tc.draw(gs.lists(gs.sampled_from(known), max_size=2, unique=True)):
        appops[name] = {op: tc.draw(gs.sampled_from(APPOP_MODES)) for op in tc.draw(gs.lists(gs.sampled_from(APPOPS), min_size=1, max_size=2, unique=True))}
    locales = {}
    for name in tc.draw(gs.lists(gs.sampled_from(known), max_size=2, unique=True)):
        locales[name] = tc.draw(gs.sampled_from(LOCALES))
    imes = C.all_imes()
    ime_pick = tc.draw(gs.lists(gs.sampled_from(imes), max_size=3, unique=True))
    cut = tc.draw(gs.integers(min_value=0, max_value=len(ime_pick)))
    ime_enabled, ime_disabled = ime_pick[:cut], ime_pick[cut:]
    ime_default = tc.draw(gs.sampled_from([None] + ime_enabled)) if ime_enabled else None
    if ime_default is not None:
        settings["secure"].pop("default_input_method", None)
    applinks = {}
    used_domains = set()
    for name in tc.draw(gs.lists(gs.sampled_from([p for p in known if C.domains(p)] or ["org.example.notes"]), max_size=2, unique=True)):
        doms = [d for d in C.domains(name) if d not in used_domains]
        sel = tc.draw(gs.lists(gs.sampled_from(doms), max_size=len(doms), unique=True)) if doms else []
        remaining = [d for d in C.domains(name) if d not in sel]
        unsel = tc.draw(gs.lists(gs.sampled_from(remaining), max_size=len(remaining), unique=True)) if remaining else []
        used_domains |= set(sel)
        applinks[name] = {"allowed": tc.draw(gs.sampled_from([None, True, False])), "selected": sel, "unselected": unsel}
    idle_pool = tc.draw(gs.lists(gs.sampled_from(known if (clean or not tc.draw(gs.weighted_booleans(0.3))) else any_pkg), max_size=3, unique=True))
    cut = tc.draw(gs.integers(min_value=0, max_value=len(idle_pool)))
    android = {
        "settings": settings,
        "darkMode": tc.draw(gs.sampled_from([None, True, False])),
        "roles": roles,
        "disabled": disabled,
        "suspended": suspended,
        "unsuspended": unsuspended,
        "permissions": permissions,
        "appOps": appops,
        "locales": locales,
        "inputMethod": {"enabled": ime_enabled, "disabled": ime_disabled, "default": ime_default},
        "dataSaver": {"enabled": tc.draw(gs.sampled_from([None, True, False]))},
        "appLinks": applinks,
        "deviceidleExempt": idle_pool[:cut],
        "deviceidleUnexempt": idle_pool[cut:],
    }
    if version >= 6:
        android["doNotDisturb"] = {"mode": tc.draw(gs.sampled_from([None, "off", "priority", "alarms", "total"]))}
    elif version <= 4 and not android["deviceidleUnexempt"] and tc.draw(gs.booleans()):
        del android["deviceidleUnexempt"]  # pre-unexempt manifests omit the key
    m = {"manifestVersion": version, "device": {"name": "phone", "user": 0, "abi": "x86_64"}, "apps": apps_obj, "android": android}
    return m


def write_manifest(m: dict, n: int) -> str:
    d = os.path.join(WORK, "manifests")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"m{n}.json")
    with open(path, "w") as f:
        json.dump(m, f)
    return path


def m_view(m: dict) -> dict:
    """Fill keys older manifest versions omit, for the oracle."""
    m = json.loads(json.dumps(m))
    m["android"].setdefault("deviceidleUnexempt", [])
    m["android"].setdefault("doNotDisturb", {"mode": None})
    m["apps"].setdefault("reown", False)
    for x in m["apps"]["managed"]:
        x.setdefault("installer", None)
    return m


# ---------------------------------------------------------------- write ↔ plan


def write_justified(cmd: dict, plan: list[str]) -> bool:
    """Is a device write announced by a plan line (the plan is the preview
    of what switch does, docs/USING.md)?"""
    argv = cmd["argv"]
    if argv[0] == "install":
        p = cmd.get("apk")
        return any(re.match(rf"^(install|upgrade|reown) +{re.escape(p)} ", l) for l in plan)
    if argv[0] == "uninstall":
        return any(l == f"remove   {argv[-1]}" for l in plan)
    import shlex

    w = shlex.split(argv[1])
    w = [x for i, x in enumerate(w) if not (x == "--user" or (i > 0 and w[i - 1] == "--user"))]
    def has(prefix, *tokens):
        return any(l.startswith(prefix) and all(t in l.split() or t in l for t in tokens) for l in plan)
    head = w[:2]
    if w[0] == "settings":
        return has("setting  ", f"{w[2]}/{w[3]}")
    if head == ["cmd", "uimode"]:
        return has("darkmode")
    if head == ["cmd", "role"]:
        role = {"android.app.role.BROWSER": "browser", "android.app.role.SMS": "sms", "android.app.role.DIALER": "dialer", "android.app.role.HOME": "home"}[w[3]]
        return has(f"role     {role} ")
    if head == ["pm", "disable-user"]:
        return has("disable  ", w[-1])
    if head in (["pm", "grant"], ["pm", "revoke"]):
        return has(f"{w[1]:<9}", w[2], w[3])
    if w[0] == "pm" and w[1] in ("set-permission-flags", "clear-permission-flags"):
        return has("permflag ", w[2], w[3])
    if head == ["appops", "set"]:
        return has("appop    ", w[2], w[3])
    if head == ["appops", "write-settings"]:
        return has("appop    ")
    if head == ["pm", "suspend"]:
        return has("suspend  ", w[-1])
    if head == ["pm", "unsuspend"]:
        return has("unsuspend ", w[-1])
    if head == ["cmd", "locale"]:
        return has("locales  ", w[3])
    if w[:2] == ["ime", "enable"]:
        return has("ime-on   ", w[-1])
    if w[:2] == ["ime", "disable"]:
        return has("ime-off  ", w[-1])
    if w[:2] == ["ime", "set"]:
        return has("ime      default")
    if head == ["cmd", "netpolicy"]:
        return has("datasaver")
    if head == ["cmd", "notification"]:
        return has("dnd")
    if head == ["pm", "set-app-links-allowed"]:
        return has("link-ok  ", w[3])
    if head == ["pm", "set-app-links-user-selection"]:
        return has("link+    " if w[4] == "true" else "link-    ", w[3], w[5])
    if head == ["cmd", "deviceidle"]:
        target = w[3]
        return has("idle-ok  " if target.startswith("+") else "idle-no  ", target[1:])
    return False


# ---------------------------------------------------------------- the machine


class Phone(hegel.StateMachine):
    def __init__(self):
        self.engine_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.manifest: dict | None = None
        self.manifest_path: str | None = None
        self.n = 0
        self.drift_seq = 0
        self.concurrent_drift = 0  # >0 while an unlocked drift runs
        self.dirty_since_switch = True  # drift or config edit since last clean switch
        self.last_switch_manifest: dict | None = None
        self.converged = False  # last switch succeeded untainted and nothing changed since
        self.pending_recovery = False  # a switch was killed or faulted

    # ------------- helpers

    def snapshot(self):
        return device_call("GET", "/state", attempts=5)

    def drift(self, body: dict) -> bool:
        with self.state_lock:
            self.drift_seq += 1
            body["id"] = f"d{self.drift_seq}-{uuid.uuid4().hex[:6]}"
        res = device_call("POST", "/admin/drift", body, attempts=5)
        self.converged = False
        self.dirty_since_switch = True
        return res is not None

    def tainted(self, r: Run) -> bool:
        return bool(r.faults) or r.killed is not None or self.concurrent_drift > 0 or r.cmds is None or getattr(r, "overlapped", False)

    def check_common(self, r: Run, m: dict, before: dict | None):
        mv = m_view(m)
        always(r.rc in CONTRACT or r.killed is not None, "engine exit status is in the documented contract (0-4)", r.details())
        if r.cmds is None:
            return
        # Floors, never pins: no install attempt below the installed version.
        if before is not None and not self.tainted(r):
            for c in r.cmds:
                if c["argv"][0] == "install":
                    cur = before["packages"].get(c["apk"])
                    always(cur is None or c["apk_version"] >= cur["version"], "the engine never attempts a downgrade", r.details(pkg=c["apk"], installed=cur and cur["version"], apk=c["apk_version"]))
        removed = [c["argv"][-1] for c in r.cmds if c["argv"][0] == "uninstall"]
        if removed:
            always(mv["apps"]["cleanup"] == "uninstall", "apps are removed only when cleanup = uninstall", r.details(removed=removed))
            decl = oracle.declared(mv)
            bad = [p for p in removed if p in decl]
            always(not bad, "cleanup never uninstalls a package the config declares or references", r.details(removed=bad, cleanup=mv["apps"]["cleanup"]))
            sometimes(True, "cleanup uninstalls an undeclared app", None)
        # Exit statuses 2 and 4 are refusals before any device write.
        if r.rc in (2, 4) and r.killed is None and r.kind != "bootstrap":
            always(not r.writes, "a refused or blocked run writes nothing to the device", r.details())

    # ------------- rules

    @hegel.rule(weight=2)
    def edit_config(self, tc):
        with self.engine_lock:
            s = self.snapshot()
            self.n += 1
            m = draw_manifest(tc, s, self.n)
            self.manifest = m
            self.manifest_path = write_manifest(m, self.n)
            self.converged = False
            self.dirty_since_switch = True
            log(f"config m{self.n}: clean={m.pop('_clean', None)} v{m['manifestVersion']} managed={[x['package'] + '@' + str(x['versionCode']) for x in m['apps']['managed']]} play={m['apps']['play']} attended={m['apps']['attended']} cleanup={m['apps']['cleanup']}")

    @hegel.rule(weight=4)
    def plan(self, tc):
        if self.manifest is None:
            return
        with self.engine_lock:
            m, path = self.manifest, self.manifest_path
            before = self.snapshot()
            seq0 = self.drift_seq
            r = run_engine("plan", converge(path))
            r.overlapped = self.drift_seq != seq0 or self.concurrent_drift > 0
            log(f"plan m{self.n}: rc={r.rc} lines={len(r.plan_lines())} faults={len(r.faults)} {r.elapsed:.1f}s")
            self.check_common(r, m, before)
            if r.cmds is not None:
                always(not r.writes, "plan never writes to the device", r.details())
            sometimes(r.rc == 0, "plan finds the device in sync", None)
            sometimes(r.rc == 3, "plan finds pending changes", None)
            sometimes(r.rc == 4, "plan is blocked on Play or attended apps", None)
            sometimes(r.rc == 1, "plan fails with an error", None)
            self.judge_plan(r, m, before)

    def judge_plan(self, r: Run, m: dict, before: dict | None):
        if before is None or self.tainted(r):
            return
        mv = m_view(m)
        after = self.snapshot()
        if after is None or {k: v for k, v in after.items() if k != "boot"} != {k: v for k, v in before.items() if k != "boot"}:
            return  # the device changed under the plan
        verdict = r.out.strip().splitlines()[-1] if r.out.strip() else ""
        if r.rc == 0:
            always(verdict == "✓ device matches manifest", "plan exit 0 prints the in-sync verdict", r.details())
            gaps = oracle.unmet(mv, before)
            always(not gaps, "plan reports in sync only when the device satisfies the config", r.details(unmet=gaps))
        if r.rc == 3:
            always(verdict.startswith("-- plan only ("), "plan exit 3 prints the pending verdict", r.details())
            gaps = oracle.unmet(mv, before)
            always(bool(gaps), "plan reports pending changes only when the device differs from the config", r.details(unmet=gaps))
        if r.rc in (0, 3, 4):
            missing = oracle.missing_presence(mv, before)
            always((r.rc == 4) == bool(missing), "plan exits 4 exactly when a Play or attended app is missing", r.details(missing=missing))

    @hegel.rule(weight=5)
    def switch(self, tc):
        if self.manifest is None:
            return
        mode = tc.draw(gs.sampled_from(["clean"] * 6 + ["kill", "kill", "kill_stage", "kill_commit"]))
        delay = tc.draw(gs.floats(min_value=0.0, max_value=4.0)) if mode == "kill" else None
        with self.engine_lock:
            self._switch(m=self.manifest, path=self.manifest_path, mode=mode, delay=delay)

    def _switch(self, m, path, mode="clean", delay=None) -> Run:
        before = self.snapshot()
        name = m["device"]["name"]
        led_before = ledger(name)
        seq0 = self.drift_seq
        r = run_engine("switch", converge(path, "--apply", "--record"), kill_after=delay, kill_on_stage=(mode == "kill_stage"), kill_on_commit=(mode == "kill_commit"))
        r.overlapped = self.drift_seq != seq0 or self.concurrent_drift > 0
        log(f"switch m{self.n} ({mode}): rc={r.rc} killed={r.killed} writes={len(r.writes)} faults={len(r.faults)} {r.elapsed:.1f}s")
        self.check_common(r, m, before)
        always(r.rc != 3 or r.killed is not None, "switch never exits 3", r.details())
        sometimes(r.killed is not None, "a switch is killed partway", None)
        sometimes(r.killed == "stage" and mode == "kill_stage", "a switch is killed while staging its generation receipt", None)
        sometimes(r.killed == "stage" and mode == "kill_commit", "a switch is killed between committing a generation manifest and its ledger line", None)
        sometimes(bool(r.faults) and r.killed is None, "a switch hits an adb transport failure", None)
        sometimes(r.rc == 0 and len(r.writes) > 0 and r.killed is None, "a switch applies changes", None)
        if r.killed is not None or r.rc not in (0,):
            if r.writes or r.killed:
                self.pending_recovery = True
        if r.cmds is not None and not self.tainted(r):
            plan = r.plan_lines()
            unjustified = [c["argv"] for c in r.writes if not write_justified(c, plan)]
            always(not unjustified, "switch writes only what its plan lists", r.details(unjustified=unjustified[:10]))
        if r.rc == 0 and r.killed is None:
            led = ledger(name)
            prev_max = max([e.get("generation", 0) for e in led_before if isinstance(e, dict)] or [0])
            new = led[len(led_before):]
            ok = len(new) == 1 and new[0].get("generation") == prev_max + 1
            saved_ok = False
            if ok:
                try:
                    with open(new[0]["manifest"]) as f:
                        saved_ok = json.load(f) == m
                except (OSError, ValueError):
                    saved_ok = False
            always(ok and saved_ok, "a successful switch records the next generation with the applied manifest", r.details(ledger_before=len(led_before), ledger_after=len(led), new=new, stderr_tail=r.err[-800:]))
            if self.pending_recovery:
                sometimes(True, "a switch converges after an interrupted one", None)
                self.pending_recovery = False
        if r.rc == 0 and r.killed is None and not self.tainted(r):
            after = self.snapshot()
            if after is not None:
                gaps = oracle.unmet(m_view(m), after)
                always(not gaps, "a successful switch leaves the device satisfying the config", r.details(unmet=gaps))
                # Idempotence: a converged device plans clean, with no writes.
                again = run_engine("plan", converge(path))
                if not self.tainted(again) and self.concurrent_drift == 0 and self.drift_seq == seq0:
                    always(again.rc == 0, "plan right after a successful switch is in sync", again.details(after_switch=r.inv, switch_stdout=r.out[-2000:]))
                    self.check_common(again, m, after)
                # Only converged if no drift started or landed since the switch began.
                self.converged = not gaps and self.drift_seq == seq0 and self.concurrent_drift == 0
                self.dirty_since_switch = False
                self.last_switch_manifest = m
        return r

    @hegel.rule(weight=2)
    def status(self, tc):
        """android-rebuild status: re-plan the last generation's manifest."""
        if self.manifest is None:
            return
        with self.engine_lock:
            name = self.manifest["device"]["name"]
            led = ledger(name)
            if not led:
                return
            last = led[-1]
            saved = os.path.join(STATE_HOME, "nix-android", name, "generations", f"{last.get('generation')}.json")
            always(os.path.isfile(saved), "the last recorded generation's manifest exists", {"last": last})
            if not os.path.isfile(saved):
                return
            converged = self.converged
            r = run_engine("status", converge(saved))
            log(f"status gen {last.get('generation')}: rc={r.rc}")
            self.check_common(r, json.load(open(saved)), None)
            if r.cmds is not None:
                always(not r.writes, "status never writes to the device", r.details())
            sometimes(r.rc == 3, "status reports drift since the last switch", None)
            if converged and not self.tainted(r) and self.last_switch_manifest is not None:
                always(r.rc == 0, "status is clean when nothing drifted since a successful switch", r.details())

    @hegel.rule(weight=1)
    def bootstrap(self, tc):
        if self.manifest is None:
            return
        with self.engine_lock:
            m, path = self.manifest, self.manifest_path
            before = self.snapshot()
            name = m["device"]["name"]
            led_before = ledger(name)
            # A person completes some Play installs while assist waits.
            installer_thread = None
            if m["apps"]["play"] and tc.draw(gs.booleans()):
                pkgs = list(m["apps"]["play"])
                def person():
                    time.sleep(1.5)
                    for p in pkgs:
                        self.drift({"op": "install", "apk": C.apk(p, 2) if p in C.APPS else C.apk(C.APPS[0], 1), "installer": C.VENDING})
                installer_thread = threading.Thread(target=person, daemon=True)
                installer_thread.start()
            r = run_engine("bootstrap", [BASH, os.path.join(SUT, "scripts/bootstrap.sh"), path, "--serial", SERIAL])
            if installer_thread:
                installer_thread.join()
            log(f"bootstrap m{self.n}: rc={r.rc} writes={len(r.writes)}")
            self.check_common(r, m, before)
            sometimes(r.rc == 0, "bootstrap completes", None)
            if r.rc == 0 and not self.tainted(r) and installer_thread is None:
                after = self.snapshot()
                if after is not None:
                    gaps = oracle.unmet(m_view(m), after)
                    always(not gaps, "a completed bootstrap leaves the device satisfying the config", r.details(unmet=gaps))
                led = ledger(name)
                always(len(led) == len(led_before) + 1, "a completed bootstrap records exactly one generation", r.details(before=len(led_before), after=len(led)))
            if r.rc != 0 and r.cmds is not None and r.killed is None:
                # Only the final phase records: an interrupted bootstrap leaves no receipt.
                led = ledger(name)
                always(len(led) == len(led_before), "an unfinished bootstrap records no generation", r.details(before=len(led_before), after=len(led)))

    # ------------- drift: the phone changes outside nix-android

    @hegel.rule(weight=3)
    def drift_rule(self, tc):
        concurrent = tc.draw(gs.weighted_booleans(0.1))
        if concurrent:
            with self.state_lock:
                self.concurrent_drift += 1
            try:
                self._drift(tc)
            finally:
                with self.state_lock:
                    self.concurrent_drift -= 1
        else:
            with self.engine_lock:
                self._drift(tc)

    def _drift(self, tc):
        s = self.snapshot()
        if s is None:
            return
        pk = sorted(s["packages"])
        kind = tc.draw(gs.sampled_from([
            "install", "update", "uninstall", "setting", "night", "data_saver", "zen", "role",
            "grant", "flags", "appop", "enabled", "suspended", "locales", "ime", "links", "idle", "ota", "keyguard",
        ]))
        third = [p for p in pk if s["packages"][p]["third_party"]]
        body: dict = {"op": kind}
        if kind == "install":
            name = tc.draw(gs.sampled_from(C.APPS))
            body.update(apk=C.apk(name, tc.draw(gs.sampled_from(C.VERSIONS))), installer=tc.draw(gs.sampled_from([None, C.VENDING, C.FDROID])))
        elif kind == "update":
            if not third:
                return
            name = tc.draw(gs.sampled_from(third))
            body.update(op="install", apk=C.apk(name, min(4, s["packages"][name]["version"] + 1)), installer=C.VENDING)
        elif kind == "uninstall":
            if not third:
                return
            body["package"] = tc.draw(gs.sampled_from(third))
        elif kind == "setting":
            ns = tc.draw(gs.sampled_from(list(SETTING_KEYS)))
            body.update(ns=ns, key=tc.draw(gs.sampled_from(SETTING_KEYS[ns])), value=tc.draw(gs.sampled_from([None] + SETTING_VALUES)))
        elif kind == "night":
            body["value"] = tc.draw(gs.sampled_from(["yes", "no"]))
        elif kind == "data_saver":
            body["value"] = tc.draw(gs.booleans())
        elif kind == "zen":
            body["value"] = tc.draw(gs.sampled_from(["0", "1", "2", "3"]))
        elif kind == "role":
            body.update(role=tc.draw(gs.sampled_from(list(oracle.ROLE_IDS.values()))), value=tc.draw(gs.sampled_from([None] + pk)))
        elif kind in ("grant", "flags"):
            cands = [(p, perm) for p in pk for perm in s["packages"][p]["runtime"]]
            if not cands:
                return
            p, perm = tc.draw(gs.sampled_from(cands))
            body.update(package=p, perm=perm)
            if kind == "grant":
                body.update(value=tc.draw(gs.booleans()), user_set=tc.draw(gs.booleans()))
            else:
                body["value"] = tc.draw(gs.lists(gs.sampled_from(C.WRITABLE_FLAGS + ["review-required"]), max_size=3, unique=True))
        elif kind == "appop":
            if not pk:
                return
            body.update(package=tc.draw(gs.sampled_from(pk)), opname=tc.draw(gs.sampled_from(APPOPS)), value=tc.draw(gs.sampled_from(APPOP_MODES)))
        elif kind in ("enabled", "suspended"):
            if not pk:
                return
            body.update(package=tc.draw(gs.sampled_from(pk)), value=tc.draw(gs.booleans()))
        elif kind == "locales":
            if not pk:
                return
            body.update(package=tc.draw(gs.sampled_from(pk)), value=tc.draw(gs.sampled_from(LOCALES)))
        elif kind == "ime":
            comp = tc.draw(gs.sampled_from(C.all_imes()))
            if tc.draw(gs.booleans()):
                body.update(op="ime_default", value=comp)
            else:
                body.update(op="ime_enabled", component=comp, value=tc.draw(gs.booleans()))
        elif kind == "links":
            withd = [p for p in pk if s["packages"][p]["domains"]]
            if not withd:
                return
            p = tc.draw(gs.sampled_from(withd))
            if tc.draw(gs.booleans()):
                body.update(op="links_allowed", package=p, value=tc.draw(gs.booleans()))
            else:
                body.update(op="link_select", package=p, domain=tc.draw(gs.sampled_from(s["packages"][p]["domains"])), value=tc.draw(gs.booleans()))
        elif kind == "idle":
            if not pk:
                return
            body.update(package=tc.draw(gs.sampled_from(pk)), value=tc.draw(gs.booleans()))
        elif kind == "keyguard":
            body["value"] = tc.draw(gs.booleans())
        ok = self.drift(body)
        tc.note(f"drift {body}")
        if ok:
            log(f"drift {kind}: {json.dumps({k: v for k, v in body.items() if k not in ('apk', 'id')})}{' apk=' + body['apk']['package'] + '@' + str(body['apk']['versionCode']) if 'apk' in body else ''}")

    # ------------- quiescent check

    @hegel.invariant(pause_faults=True)
    def converges_once_faults_stop(self, tc):
        """With faults paused, repeated switches converge: an interrupted or
        faulted switch is always recoverable by rerunning it (USING.md)."""
        if self.manifest is None:
            return
        with self.engine_lock:
            if not wait_device(time.time() + 60):
                unreachable("the device stays unreachable 60 s after faults stop", None)
                return
            log("quiescent check: assertions start")
            m, path = self.manifest, self.manifest_path
            rcs = []
            for _ in range(3):
                r = self._switch(m, path)
                rcs.append(r.rc)
                if r.rc != 1 or not r.faults:
                    break
            final = rcs[-1]
            if final == 0:
                sometimes(True, "the quiescent switch converges", None)
            # Exit 1 without transport faults is a declared-state error (e.g. a
            # permission the app does not request); 2/4 are refusals. A
            # fault-free run must never end in a transport error loop.
            always(not (final == 1 and r.faults), "switch converges once faults stop", r.details(rcs=rcs))


# ---------------------------------------------------------------- startup


def initial_state(tc) -> dict:
    pk = {}
    def entry(name, version, third, installer=None):
        a = C.apk(name, version)
        return {
            "version": version,
            "third_party": third,
            "installer": installer,
            "disabled": False,
            "suspended": False,
            "runtime": {p: {"granted": tc.draw(gs.booleans()), "flags": sorted(tc.draw(gs.lists(gs.sampled_from(C.WRITABLE_FLAGS), max_size=1, unique=True)))} for p in a["runtime"]},
            "install_perms": a["install"],
            "appops": {},
            "locales": [],
            "domains": a["domains"],
            "links_allowed": True,
            "links_selected": [],
            "imes": a["imes"],
            "apk_signer": "a",
        }
    for name in C.SYSTEM:
        pk[name] = entry(name, 1, False)
        pk[name]["domains"] = []
    for name in tc.draw(gs.lists(gs.sampled_from(C.APPS), max_size=5, unique=True)):
        pk[name] = entry(name, tc.draw(gs.sampled_from(C.VERSIONS)), True, tc.draw(gs.sampled_from([None, C.VENDING, C.FDROID])))
    return {
        "packages": pk,
        "ime_enabled": ["com.android.inputmethod.latin/.LatinIME"],
        "settings": {"global": {"zen_mode": "0"}, "secure": {"default_input_method": "com.android.inputmethod.latin/.LatinIME"}, "system": {}},
        "idle_system": ["com.google.android.gms"],
        "idle_user": [],
        "roles": {"android.app.role.DIALER": "com.android.dialer"},
    }


@hegel.main(phases=[hegel.Phase.generate])
def workload(tc):
    log("timeline setup")
    st = initial_state(tc)
    while device_call("POST", "/admin/reset", {"state": st}, attempts=1) is None:
        time.sleep(0.2)
    log(f"device reset: third-party={[p for p, v in st['packages'].items() if v['third_party']]}")
    open("/timeline-ready", "w").close()
    reachable("the workload starts", None)
    hegel.run_state_machine(tc, Phone(), steps=2**63 - 1, min_concurrency=1, max_concurrency=3)


def main():
    C.write_apks()
    wait_device()
    log("device is up")
    setup_complete({"device": SERIAL})
    while not os.path.exists("/workload-active"):
        time.sleep(0.1)
    workload()


if __name__ == "__main__":
    main()
