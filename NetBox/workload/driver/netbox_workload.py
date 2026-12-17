"""Antithesis workload for NetBox (v4.7.7).

A hegel concurrent state machine that drives NetBox's REST API on two API
nodes at once, and checks guarantees NetBox makes about its data:

* IPAM "next available" allocation never hands out an address or prefix that
  is already allocated.
* A VRF with enforce_unique never holds two copies of one IP address.
* Two devices never occupy the same rack units on the same face.
* Cached counters (Device.interface_count, Prefix.children / _depth,
  Region._depth) match the data they summarize once faults stop.
* Region trees (ltree) stay acyclic.
* A conditional PATCH (If-Match) succeeds at most once per ETag.
* Concurrent PATCHes to different fields of one object don't revert each other.
* Acknowledged creates survive, and acknowledged deletes stay deleted.

Every check is an Antithesis SDK assertion. Rules never raise: an exception in
a rule would end hegel's test case and the driver.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

import hegel
import requests
from antithesis.assertions import always, reachable, sometimes, unreachable
from antithesis.lifecycle import setup_complete
from hegel import generators as gs

URLS = os.environ.get("NETBOX_URLS", "http://netbox1:8080,http://netbox2:8080").split(",")
NODES = [u.split("//")[1].split(":")[0] for u in URLS]
LOCAL = os.environ.get("NETBOX_LOCAL") == "1"
TIMEOUT = (3, 10)  # connect, read
AMBIGUITY_WINDOW = 60.0
STOP_FAULTS_SECONDS = 180  # the whole quiescent check fits in this window
RECOVERY_DEADLINE = 120   # killed containers restart, then gunicorn boots

ADMIN_USER = "admin"
ADMIN_PASSWORD = "antithesis-admin-pw"

RACK_UNITS = 8
TREE_CANDIDATES = [
    "172.16.0.0/16",
    "172.16.0.0/20",
    "172.16.0.0/22",
    "172.16.4.0/22",
    "172.16.0.0/24",
    "172.16.1.0/24",
    "172.16.4.0/24",
    "172.16.5.0/24",
]
UNIQ_ADDRESSES = ["10.70.0.1/32", "10.70.0.2/32", "10.70.0.3/32"]
REGION_COUNT = 5


def log(msg: str, **kw) -> None:
    line = {"ts": round(time.time(), 3), "msg": msg, **kw}
    print(json.dumps(line, default=str), flush=True)


class Unknown(Exception):
    """A request whose outcome is unknown: timeout, connection error or 5xx."""


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

_local = threading.local()
AUTH = {"header": ""}


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        _local.s = s
    return s


def call(node: int, method: str, path: str, *, body=None, headers=None, params=None,
         timeout=TIMEOUT) -> requests.Response:
    """Send one request. Raise Unknown when the outcome can't be known."""
    h = {"Authorization": AUTH["header"], "Accept": "application/json"}
    if headers:
        h.update(headers)
    try:
        r = session().request(method, URLS[node] + path, json=body, headers=h,
                              params=params, timeout=timeout)
    except requests.RequestException as e:
        # Drop the session: its connection may be wedged.
        _local.s = None
        raise Unknown(f"{type(e).__name__}") from None
    is500 = r.status_code >= 500
    details = {"node": NODES[node], "method": method, "path": path,
               "body": r.text[:600] if is500 else ""}
    always(not (is500 and "does not exist" in r.text),
           "NetBox never answers HTTP 500 DoesNotExist for a request that raced a delete", details)
    always(not (is500 and "deadlock detected" in r.text),
           "NetBox never answers HTTP 500 because its own writes deadlock", details)
    if is500:
        reachable("a NetBox node answers with a 5xx error", {"node": NODES[node], "path": path,
                                                             "method": method,
                                                             "status": r.status_code,
                                                             "body": r.text[:600]})
        log("5xx", node=NODES[node], method=method, path=path, status=r.status_code,
            body=r.text[:600])
        raise Unknown(f"HTTP {r.status_code}")
    return r


def list_all(node: int, path: str, params: dict) -> list[dict]:
    """One GET of a list endpoint, with every result in one page: one SQL
    query, so one consistent snapshot."""
    p = dict(params)
    p["limit"] = 5000
    r = call(node, "GET", path, params=p, timeout=(3, 30))
    if r.status_code != 200:
        raise Unknown(f"list {path}: HTTP {r.status_code}")
    data = r.json()
    if data.get("next"):
        raise Unknown("list did not fit in one page")
    return data["results"]


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------

@dataclass
class Write:
    value: str
    sent: float
    acked: float | None = None


@dataclass
class Register:
    """The history of one field of one object, for the lost-update check."""
    writes: list[Write] = field(default_factory=list)

    def may_return(self, got: str, start: float, end: float) -> bool:
        def overwritten_before(w: Write, t: float) -> bool:
            return w.acked is not None and any(
                w2.sent > w.acked and w2.acked is not None and w2.acked < t for w2 in self.writes)
        return any(w.value == got and w.sent < end and not overwritten_before(w, start)
                   for w in self.writes)

    def prune(self, now: float) -> None:
        keep = []
        for w in self.writes:
            if w.acked is None and w.sent < now - AMBIGUITY_WINDOW:
                continue
            if w.acked is not None and any(
                    w2.sent > w.acked and w2.acked is not None and w2.acked < now - 2 * TIMEOUT[1]
                    for w2 in self.writes):
                continue
            keep.append(w)
        if keep:
            self.writes = keep


@dataclass
class Tracked:
    """An object the workload created. live: created and acknowledged, and no
    delete sent. maybe: its existence is unknown."""
    id: int
    key: str
    live: bool = True
    info: dict = field(default_factory=dict)


class Model:
    def __init__(self, ids: dict) -> None:
        self.ids = ids
        self.lock = threading.Lock()
        self.counter = itertools.count(1)
        self.alloc_ips: dict[int, Tracked] = {}
        self.alloc_prefixes: dict[int, Tracked] = {}
        self.uniq_ips: dict[int, Tracked] = {}
        self.devices: dict[int, Tracked] = {}
        self.ifaces: dict[int, Tracked] = {}
        self.tree_prefixes: dict[int, Tracked] = {}
        self.cables: dict[int, Tracked] = {}
        self.deleted: dict[str, set[int]] = {"ip": set(), "device": set()}
        self.etags_won: set[str] = set()
        self.registers = {f: Register([Write(ids["lu_initial"][f], 0.0, 0.0)])
                          for f in ("description", "comments")}

    def next(self) -> int:
        with self.lock:
            return next(self.counter)


# ---------------------------------------------------------------------------
# Run setup: wait for NetBox, create the fixed objects, report setup complete
# ---------------------------------------------------------------------------

def wait_until(what: str, fn) -> object:
    last = None
    while True:
        try:
            out = fn()
            if out is not None and out is not False:
                return out
            reason = "not ready"
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"[:200]
        if reason != last:
            log("waiting", what=what, reason=reason)
            last = reason
        time.sleep(1)


def node_up(node: int) -> bool:
    r = session().get(URLS[node] + "/api/", timeout=TIMEOUT)
    return r.status_code in (200, 403)


def provision_token() -> str:
    r = session().post(URLS[0] + "/api/users/tokens/provision/",
                       json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
                       timeout=TIMEOUT)
    if r.status_code != 201:
        raise RuntimeError(f"provision: HTTP {r.status_code} {r.text[:200]}")
    t = r.json()
    if t.get("version") == 2:
        return f"Bearer nbt_{t['key']}.{t['token']}"
    return f"Token {t['token']}"


def get_or_create(path: str, lookup: dict, body: dict) -> dict:
    def attempt():
        r = call(0, "GET", path, params=lookup)
        if r.status_code == 200 and r.json()["count"] > 0:
            return r.json()["results"][0]
        r = call(0, "POST", path, body=body)
        if r.status_code == 201:
            return r.json()
        raise RuntimeError(f"POST {path}: HTTP {r.status_code} {r.text[:300]}")
    return wait_until(f"create {path} {lookup}", attempt)


def admin_setup() -> dict:
    ids: dict = {}
    site = get_or_create("/api/dcim/sites/", {"slug": "s1"},
                         {"name": "s1", "slug": "s1", "status": "active"})
    ids["site"] = site["id"]
    mfr = get_or_create("/api/dcim/manufacturers/", {"slug": "m1"}, {"name": "m1", "slug": "m1"})
    role = get_or_create("/api/dcim/device-roles/", {"slug": "role1"},
                         {"name": "role1", "slug": "role1", "color": "ff0000"})
    ids["role"] = role["id"]
    ids["dtypes"] = {}
    for slug, height, full in (("dt-1u", 1, True), ("dt-2u", 2, True), ("dt-half", 1, False)):
        dt = get_or_create("/api/dcim/device-types/", {"slug": slug},
                           {"manufacturer": mfr["id"], "model": slug, "slug": slug,
                            "u_height": height, "is_full_depth": full})
        ids["dtypes"][slug] = {"id": dt["id"], "height": height, "full": full}
    rack = get_or_create("/api/dcim/racks/", {"name": "rack-a", "site_id": site["id"]},
                         {"name": "rack-a", "site": site["id"], "status": "active",
                          "u_height": RACK_UNITS, "width": 19})
    ids["rack"] = rack["id"]
    ids["cnt"] = []
    for name in ("cnt-a", "cnt-b"):
        d = get_or_create("/api/dcim/devices/", {"name": name, "site_id": site["id"]},
                          {"name": name, "site": site["id"], "role": role["id"],
                           "device_type": ids["dtypes"]["dt-1u"]["id"], "status": "active"})
        ids["cnt"].append(d["id"])
    for name, uniq in (("alloc", False), ("uniq", True), ("tree", False)):
        v = get_or_create("/api/ipam/vrfs/", {"name": name},
                          {"name": name, "enforce_unique": uniq})
        ids[f"vrf_{name}"] = v["id"]
    p = get_or_create("/api/ipam/prefixes/", {"prefix": "10.50.0.0/28", "vrf_id": ids["vrf_alloc"]},
                      {"prefix": "10.50.0.0/28", "vrf": ids["vrf_alloc"], "status": "active"})
    ids["ip_pool"] = p["id"]
    p = get_or_create("/api/ipam/prefixes/", {"prefix": "10.60.0.0/24", "vrf_id": ids["vrf_alloc"]},
                      {"prefix": "10.60.0.0/24", "vrf": ids["vrf_alloc"], "status": "container"})
    ids["prefix_pool"] = p["id"]
    ids["regions"] = []
    for i in range(REGION_COUNT):
        r = get_or_create("/api/dcim/regions/", {"slug": f"reg-{i}"},
                          {"name": f"reg-{i}", "slug": f"reg-{i}"})
        ids["regions"].append(r["id"])
    for name in ("etag-site", "lu-site"):
        s = get_or_create("/api/dcim/sites/", {"slug": name},
                          {"name": name, "slug": name, "status": "active"})
        ids[name] = s["id"]
        ids.setdefault("lu_initial", {"description": s.get("description", ""),
                                      "comments": s.get("comments", "")})
    lu = call(0, "GET", f"/api/dcim/sites/{ids['lu-site']}/").json()
    ids["lu_initial"] = {"description": lu["description"], "comments": lu["comments"]}
    return ids


def wait_all_nodes(deadline: float | None = None) -> bool:
    for node in range(len(URLS)):
        while True:
            try:
                r = call(node, "GET", "/api/dcim/sites/", params={"limit": 1})
                if r.status_code == 200:
                    break
            except Unknown:
                pass
            if deadline is not None and time.monotonic() > deadline:
                return False
            time.sleep(1)
    return True


# ---------------------------------------------------------------------------
# Checks over one snapshot
# ---------------------------------------------------------------------------

def units(d: dict, dtypes_by_id: dict) -> tuple[set[int], set[str]] | None:
    if d.get("position") is None:
        return None
    dt = dtypes_by_id[d["device_type"]["id"]]
    pos = int(float(d["position"]))
    faces = {"front", "rear"} if dt["full"] else {(d.get("face") or {}).get("value") or "front"}
    return set(range(pos, pos + dt["height"])), faces


def rack_overlaps(devs: list[dict], dtypes_by_id: dict) -> list[tuple]:
    placed = [(d, units(d, dtypes_by_id)) for d in devs]
    placed = [(d, u) for d, u in placed if u]
    out = []
    for (a, (ua, fa)), (b, (ub, fb)) in itertools.combinations(placed, 2):
        if ua & ub and fa & fb:
            out.append({"units": sorted(ua & ub), "devices": [device_summary(x, dtypes_by_id)
                                                              for x in (a, b)]})
    return out


def device_summary(d: dict, dtypes_by_id: dict) -> dict:
    dt = dtypes_by_id[d["device_type"]["id"]]
    return {"id": d["id"], "name": d["name"], "position": d["position"],
            "face": (d.get("face") or {}).get("value"), "u_height": dt["height"],
            "full_depth": dt["full"], "created": d.get("created"),
            "last_updated": d.get("last_updated")}


def change_log(node: int, model: str, ids: list[int]) -> list[dict]:
    """NetBox's own change log for the given objects: every committed change,
    with its request ID, so a failure shows which requests produced the state."""
    out = []
    for oid in ids:
        try:
            for c in list_all(node, "/api/core/object-changes/",
                              {"changed_object_type": model, "changed_object_id": oid}):
                pre, post = c.get("prechange_data") or {}, c.get("postchange_data") or {}
                keep = ("position", "face", "rack", "prefix", "vrf", "device")
                out.append({"id": oid, "time": c["time"], "action": (c.get("action") or {}).get("value"),
                            "request_id": c.get("request_id"),
                            "pre": {k: pre.get(k) for k in keep if k in pre},
                            "post": {k: post.get(k) for k in keep if k in post}})
        except Unknown:
            out.append({"id": oid, "error": "change log read failed"})
    return sorted(out, key=lambda c: c.get("time") or "")


def duplicates(objs: list[dict], key: str) -> dict[str, list[int]]:
    seen: dict[str, list[int]] = {}
    for o in objs:
        seen.setdefault(o[key], []).append(o["id"])
    return {k: v for k, v in seen.items() if len(v) > 1}


def prefix_hierarchy_errors(prefixes: list[dict]) -> list[dict]:
    nets = [(p, ipaddress.ip_network(p["prefix"])) for p in prefixes]
    errs = []
    for p, n in nets:
        depth = len({str(m) for q, m in nets if m != n and n.subnet_of(m)})
        children = sum(1 for q, m in nets if m != n and m.subnet_of(n))
        if p["_depth"] != depth or p["children"] != children:
            errs.append({"id": p["id"], "prefix": p["prefix"], "_depth": p["_depth"],
                         "expected_depth": depth, "children": p["children"],
                         "expected_children": children})
    return errs


def region_errors(regions: list[dict]) -> list[dict]:
    by_id = {r["id"]: r for r in regions}
    errs = []
    for r in regions:
        seen, cur, depth = set(), r, 0
        while cur.get("parent"):
            if cur["id"] in seen:
                errs.append({"id": r["id"], "error": "cycle"})
                break
            seen.add(cur["id"])
            pid = cur["parent"]["id"]
            if pid not in by_id:
                break
            cur = by_id[pid]
            depth += 1
        else:
            if r["_depth"] != depth:
                errs.append({"id": r["id"], "name": r["name"], "_depth": r["_depth"],
                             "expected_depth": depth})
    return errs


# ---------------------------------------------------------------------------
# The state machine
# ---------------------------------------------------------------------------

class NetBox(hegel.StateMachine):
    def __init__(self, model: Model) -> None:
        self.m = model
        self.ids = model.ids
        self.dtypes_by_id = {v["id"]: v for v in self.ids["dtypes"].values()}

    def node(self, tc) -> int:
        return tc.draw(gs.integers(min_value=0, max_value=len(URLS) - 1))

    def pick(self, tc, table: dict[int, Tracked]) -> Tracked | None:
        with self.m.lock:
            keys = sorted(table)
        if not keys:
            return None
        return table.get(tc.draw(gs.sampled_from(keys)))

    def delete(self, tc, path: str, table: dict[int, Tracked], kind: str) -> None:
        t = self.pick(tc, table)
        if t is None:
            return
        node = self.node(tc)
        with self.m.lock:
            t.live = False  # from now on, its existence is unknown
        try:
            r = call(node, "DELETE", f"{path}{t.id}/")
        except Unknown:
            return
        if r.status_code in (204, 404):
            with self.m.lock:
                table.pop(t.id, None)
                if kind in self.m.deleted and r.status_code == 204:
                    self.m.deleted[kind].add(t.id)

    # --- IPAM: next available IP ------------------------------------------

    @hegel.rule(weight=4)
    def alloc_ip(self, tc) -> None:
        node = self.node(tc)
        n = tc.draw(gs.integers(min_value=1, max_value=3))
        body = [{"description": f"alloc-{self.m.next()}"} for _ in range(n)]
        try:
            r = call(node, "POST", f"/api/ipam/prefixes/{self.ids['ip_pool']}/available-ips/",
                     body=body if n > 1 else body[0])
        except Unknown:
            return
        if r.status_code == 409:
            reachable("available-ips reports the pool exhausted", {"requested": n})
            return
        if r.status_code != 201:
            log("alloc_ip unexpected", status=r.status_code, body=r.text[:300])
            return
        got = r.json() if isinstance(r.json(), list) else [r.json()]
        sometimes(n > 1, "available-ips allocates several addresses in one request", {"n": n})
        with self.m.lock:
            live = {t.key: t.id for t in self.m.alloc_ips.values() if t.live}
            for ip in got:
                clash = live.get(ip["address"])
                always(clash is None, "available-ips never hands out an address that is already allocated",
                       {"address": ip["address"], "new_id": ip["id"], "existing_id": clash,
                        "node": NODES[node]})
                self.m.alloc_ips[ip["id"]] = Tracked(ip["id"], ip["address"])
                live[ip["address"]] = ip["id"]

    @hegel.rule(weight=3)
    def release_ip(self, tc) -> None:
        self.delete(tc, "/api/ipam/ip-addresses/", self.m.alloc_ips, "ip")

    # --- IPAM: next available prefix --------------------------------------

    @hegel.rule(weight=2)
    def alloc_prefix(self, tc) -> None:
        node = self.node(tc)
        length = tc.draw(gs.integers(min_value=25, max_value=28))
        try:
            r = call(node, "POST", f"/api/ipam/prefixes/{self.ids['prefix_pool']}/available-prefixes/",
                     body={"prefix_length": length, "status": "active"})
        except Unknown:
            return
        if r.status_code == 409:
            reachable("available-prefixes reports the container full", {"length": length})
            return
        if r.status_code != 201:
            log("alloc_prefix unexpected", status=r.status_code, body=r.text[:300])
            return
        p = r.json()
        new = ipaddress.ip_network(p["prefix"])
        with self.m.lock:
            clash = [t.key for t in self.m.alloc_prefixes.values()
                     if t.live and ipaddress.ip_network(t.key).overlaps(new)]
            always(not clash, "available-prefixes never hands out a prefix overlapping an allocated one",
                   {"prefix": p["prefix"], "id": p["id"], "overlaps": clash, "node": NODES[node]})
            self.m.alloc_prefixes[p["id"]] = Tracked(p["id"], p["prefix"])

    @hegel.rule(weight=2)
    def release_prefix(self, tc) -> None:
        self.delete(tc, "/api/ipam/prefixes/", self.m.alloc_prefixes, "prefix")

    # --- IPAM: enforce_unique VRF -----------------------------------------

    @hegel.rule(weight=4)
    def create_uniq_ip(self, tc) -> None:
        node = self.node(tc)
        addr = tc.draw(gs.sampled_from(UNIQ_ADDRESSES))
        try:
            r = call(node, "POST", "/api/ipam/ip-addresses/",
                     body={"address": addr, "vrf": self.ids["vrf_uniq"], "status": "active"})
        except Unknown:
            return
        if r.status_code == 400:
            reachable("NetBox rejects a duplicate IP in an enforce_unique VRF", {"address": addr})
            return
        if r.status_code != 201:
            return
        ip = r.json()
        with self.m.lock:
            self.m.uniq_ips[ip["id"]] = Tracked(ip["id"], addr)

    @hegel.rule(weight=3)
    def delete_uniq_ip(self, tc) -> None:
        self.delete(tc, "/api/ipam/ip-addresses/", self.m.uniq_ips, "ip")

    # --- DCIM: rack placement ---------------------------------------------

    @hegel.rule(weight=4)
    def place_device(self, tc) -> None:
        node = self.node(tc)
        slug = tc.draw(gs.sampled_from(sorted(self.ids["dtypes"])))
        dt = self.ids["dtypes"][slug]
        pos = tc.draw(gs.integers(min_value=1, max_value=RACK_UNITS - dt["height"] + 1))
        face = tc.draw(gs.sampled_from(["front", "rear"]))
        name = f"rk-{self.m.next()}"
        try:
            r = call(node, "POST", "/api/dcim/devices/", body={
                "name": name, "device_type": dt["id"], "role": self.ids["role"],
                "site": self.ids["site"], "rack": self.ids["rack"], "position": pos,
                "face": face, "status": "active"})
        except Unknown:
            return
        if r.status_code == 400:
            reachable("NetBox rejects a device placed in occupied rack units", {"pos": pos})
            return
        if r.status_code != 201:
            return
        d = r.json()
        with self.m.lock:
            self.m.devices[d["id"]] = Tracked(d["id"], name)

    @hegel.rule(weight=2)
    def move_device(self, tc) -> None:
        t = self.pick(tc, self.m.devices)
        if t is None:
            return
        node = self.node(tc)
        pos = tc.draw(gs.integers(min_value=1, max_value=RACK_UNITS - 1))
        try:
            r = call(node, "PATCH", f"/api/dcim/devices/{t.id}/", body={"position": pos})
        except Unknown:
            return
        if r.status_code == 200:
            reachable("a device moves to new rack units", {"pos": pos})

    @hegel.rule(weight=3)
    def remove_device(self, tc) -> None:
        self.delete(tc, "/api/dcim/devices/", self.m.devices, "device")

    # --- DCIM: cables and traced paths ----------------------------------------

    @hegel.rule(weight=3)
    def connect_cable(self, tc) -> None:
        a, b = self.pick(tc, self.m.ifaces), self.pick(tc, self.m.ifaces)
        if a is None or b is None or a.id == b.id:
            return
        node = self.node(tc)
        term = lambda i: [{"object_type": "dcim.interface", "object_id": i}]  # noqa: E731
        try:
            r = call(node, "POST", "/api/dcim/cables/", body={
                "a_terminations": term(a.id), "b_terminations": term(b.id), "status": "connected"})
        except Unknown:
            return
        if r.status_code == 201:
            with self.m.lock:
                self.m.cables[r.json()["id"]] = Tracked(r.json()["id"], f"{a.id}-{b.id}")
        elif r.status_code == 400:
            reachable("NetBox rejects a cable to an interface that is already cabled", {})

    @hegel.rule(weight=2)
    def delete_cable(self, tc) -> None:
        self.delete(tc, "/api/dcim/cables/", self.m.cables, "cable")

    # --- DCIM: interface counter cache ------------------------------------

    @hegel.rule(weight=4)
    def create_ifaces(self, tc) -> None:
        node = self.node(tc)
        dev = tc.draw(gs.sampled_from(self.ids["cnt"]))
        n = tc.draw(gs.integers(min_value=1, max_value=3))
        body = [{"device": dev, "name": f"if-{self.m.next()}", "type": "1000base-t"} for _ in range(n)]
        try:
            r = call(node, "POST", "/api/dcim/interfaces/", body=body if n > 1 else body[0])
        except Unknown:
            return
        if r.status_code != 201:
            return
        got = r.json() if isinstance(r.json(), list) else [r.json()]
        with self.m.lock:
            for i in got:
                self.m.ifaces[i["id"]] = Tracked(i["id"], i["name"])

    @hegel.rule(weight=2)
    def move_iface(self, tc) -> None:
        t = self.pick(tc, self.m.ifaces)
        if t is None:
            return
        node = self.node(tc)
        dev = tc.draw(gs.sampled_from(self.ids["cnt"]))
        try:
            r = call(node, "PATCH", f"/api/dcim/interfaces/{t.id}/", body={"device": dev})
        except Unknown:
            return
        if r.status_code == 200:
            reachable("an interface moves to another device", {})

    @hegel.rule(weight=3)
    def delete_ifaces(self, tc) -> None:
        bulk = tc.draw(gs.weighted_booleans(0.3))
        if not bulk:
            self.delete(tc, "/api/dcim/interfaces/", self.m.ifaces, "iface")
            return
        picks = {t.id for t in (self.pick(tc, self.m.ifaces) for _ in range(3)) if t}
        if not picks:
            return
        node = self.node(tc)
        with self.m.lock:
            for i in picks:
                if i in self.m.ifaces:
                    self.m.ifaces[i].live = False
        try:
            r = call(node, "DELETE", "/api/dcim/interfaces/", body=[{"id": i} for i in picks])
        except Unknown:
            return
        if r.status_code == 204:
            reachable("a bulk delete of interfaces succeeds", {"n": len(picks)})
            with self.m.lock:
                for i in picks:
                    self.m.ifaces.pop(i, None)

    # --- IPAM: prefix hierarchy cache -------------------------------------

    @hegel.rule(weight=4)
    def create_tree_prefix(self, tc) -> None:
        node = self.node(tc)
        pfx = tc.draw(gs.sampled_from(TREE_CANDIDATES))
        try:
            r = call(node, "POST", "/api/ipam/prefixes/",
                     body={"prefix": pfx, "vrf": self.ids["vrf_tree"], "status": "active"})
        except Unknown:
            return
        if r.status_code == 201:
            with self.m.lock:
                self.m.tree_prefixes[r.json()["id"]] = Tracked(r.json()["id"], pfx)

    @hegel.rule(weight=2)
    def change_tree_prefix(self, tc) -> None:
        t = self.pick(tc, self.m.tree_prefixes)
        if t is None:
            return
        node = self.node(tc)
        pfx = tc.draw(gs.sampled_from(TREE_CANDIDATES))
        try:
            r = call(node, "PATCH", f"/api/ipam/prefixes/{t.id}/", body={"prefix": pfx})
        except Unknown:
            return
        if r.status_code == 200:
            reachable("a prefix changes its network", {})

    @hegel.rule(weight=3)
    def delete_tree_prefix(self, tc) -> None:
        self.delete(tc, "/api/ipam/prefixes/", self.m.tree_prefixes, "prefix")

    # --- DCIM: region tree ------------------------------------------------

    @hegel.rule(weight=3)
    def move_region(self, tc) -> None:
        node = self.node(tc)
        regs = self.ids["regions"]
        rid = tc.draw(gs.sampled_from(regs))
        parent = tc.draw(gs.one_of(gs.just(None), gs.sampled_from(regs)))
        try:
            r = call(node, "PATCH", f"/api/dcim/regions/{rid}/", body={"parent": parent})
        except Unknown:
            return
        if r.status_code == 200 and parent is not None:
            reachable("a region moves under another region", {})
        elif r.status_code == 400:
            reachable("NetBox rejects a region move that would create a cycle", {})

    # --- ETag / If-Match ----------------------------------------------------

    @hegel.rule(weight=3)
    def conditional_patch(self, tc) -> None:
        a, b = self.node(tc), self.node(tc)
        sid = self.ids["etag-site"]
        try:
            g = call(a, "GET", f"/api/dcim/sites/{sid}/")
        except Unknown:
            return
        etag = g.headers.get("ETag")
        if g.status_code != 200 or not etag:
            unreachable("a GET of a site returns no ETag", {"status": g.status_code})
            return
        val = f"etag-{self.m.next()}"
        try:
            r = call(b, "PATCH", f"/api/dcim/sites/{sid}/", body={"description": val},
                     headers={"If-Match": etag})
        except Unknown:
            return
        if r.status_code == 412:
            reachable("a conditional PATCH is rejected with 412", {})
            return
        if r.status_code != 200:
            return
        with self.m.lock:
            always(etag not in self.m.etags_won,
                   "a conditional PATCH succeeds at most once per ETag",
                   {"etag": etag, "value": val, "get_node": NODES[a], "patch_node": NODES[b],
                    "new_etag": r.headers.get("ETag")})
            self.m.etags_won.add(etag)

    # --- Lost updates across fields -----------------------------------------

    @hegel.rule(weight=3)
    def field_patch(self, tc) -> None:
        node = self.node(tc)
        fld = tc.draw(gs.sampled_from(["description", "comments"]))
        val = f"{fld[:4]}-{self.m.next()}"
        w = Write(val, time.monotonic())
        reg = self.m.registers[fld]
        with self.m.lock:
            reg.writes.append(w)
        try:
            r = call(node, "PATCH", f"/api/dcim/sites/{self.ids['lu-site']}/", body={fld: val})
        except Unknown:
            return
        if r.status_code == 200:
            with self.m.lock:
                w.acked = time.monotonic()
                reg.prune(w.acked)

    @hegel.rule(weight=2)
    def field_read(self, tc) -> None:
        node = self.node(tc)
        start = time.monotonic()
        try:
            r = call(node, "GET", f"/api/dcim/sites/{self.ids['lu-site']}/")
        except Unknown:
            return
        end = time.monotonic()
        if r.status_code != 200:
            return
        self.check_registers(r.json(), start, end, NODES[node])

    def check_registers(self, site: dict, start: float, end: float, where: str) -> None:
        with self.m.lock:
            for fld, reg in self.m.registers.items():
                ok = reg.may_return(site[fld], start, end)
                always(ok, "a PATCH of one field never reverts another field's acknowledged update",
                       {"field": fld, "read": site[fld], "node": where,
                        "candidates": [(w.value, w.acked is not None) for w in reg.writes[-6:]]})

    # --- Snapshot audits, valid at any moment ---------------------------------

    @hegel.rule(weight=2)
    def audit(self, tc) -> None:
        node = self.node(tc)
        what = tc.draw(gs.sampled_from(["rack", "uniq", "alloc"]))
        try:
            self.run_audit(node, what)
        except Unknown:
            return

    def run_audit(self, node: int, what: str) -> None:
        if what == "rack":
            devs = list_all(node, "/api/dcim/devices/", {"rack_id": self.ids["rack"]})
            bad = rack_overlaps(devs, self.dtypes_by_id)
            sometimes(len(devs) >= 4, "the rack holds 4 or more devices", {"n": len(devs)})
            details = {"overlaps": bad[:3], "node": NODES[node]}
            if bad:
                ids = sorted({d["id"] for o in bad[:3] for d in o["devices"]})
                details["change_log"] = change_log(node, "dcim.device", ids)
                log("rack overlap", **details)
            always(not bad, "two devices never occupy the same rack units on the same face", details)
        elif what == "uniq":
            ips = list_all(node, "/api/ipam/ip-addresses/", {"vrf_id": self.ids["vrf_uniq"]})
            dup = duplicates(ips, "address")
            always(not dup, "an enforce_unique VRF never holds two copies of one address",
                   {"duplicates": dup, "node": NODES[node]})
        else:
            ips = list_all(node, "/api/ipam/ip-addresses/", {"vrf_id": self.ids["vrf_alloc"]})
            dup = duplicates(ips, "address")
            sometimes(len(ips) >= 10, "the available-ips pool is nearly full", {"n": len(ips)})
            always(not dup, "the allocation VRF never holds two copies of one address",
                   {"duplicates": dup, "node": NODES[node]})
            pfx = list_all(node, "/api/ipam/prefixes/", {"vrf_id": self.ids["vrf_alloc"],
                                                         "within": "10.60.0.0/24"})
            nets = [(p["prefix"], ipaddress.ip_network(p["prefix"])) for p in pfx]
            ov = [(a, b) for (a, x), (b, y) in itertools.combinations(nets, 2) if x.overlaps(y)]
            always(not ov, "prefixes allocated from one container never overlap",
                   {"overlaps": ov[:5], "node": NODES[node]})

    # --- Quiescent check ------------------------------------------------------

    @hegel.invariant(pause_faults=True)
    def quiescent(self, tc) -> None:
        # hegel's pause_faults runs $ANTITHESIS_FAULT_CONTROL, which only test
        # commands get; the driver is the container's main process, so pause
        # with $ANTITHESIS_STOP_FAULTS as well. It restores killed containers
        # and holds faults off for the whole window; they resume on their own.
        stop = os.environ.get("ANTITHESIS_STOP_FAULTS")
        if stop:
            rc = subprocess.run([stop, str(STOP_FAULTS_SECONDS)], check=False).returncode
            log("quiescent check: stopped faults", seconds=STOP_FAULTS_SECONDS, rc=rc)
            sometimes(rc == 0, "a quiescent check stops faults", {"rc": rc})
        elif not LOCAL:
            unreachable("ANTITHESIS_STOP_FAULTS is missing in the driver", {})
        log("quiescent check: waiting for recovery")
        ok = wait_all_nodes(deadline=time.monotonic() + RECOVERY_DEADLINE)
        always(ok, "NetBox serves requests on every node once faults stop", {})
        if not ok:
            return
        log("quiescent check: assertions start")
        try:
            for what in ("rack", "uniq", "alloc"):
                self.run_audit(0, what)
            self.stable("cached interface counts match the interfaces once faults stop",
                        self.counter_errors)
            self.stable("interface cable fields and traced paths match the cables once faults stop",
                        self.cable_errors)
            self.stable("prefix _depth and children match the prefix tree once faults stop",
                        self.tree_errors)
            self.stable("region _depth matches the parent chain, with no cycles, once faults stop",
                        lambda: region_errors(list_all(0, "/api/dcim/regions/", {})))
            self.durability()
            start = time.monotonic()
            site = call(1, "GET", f"/api/dcim/sites/{self.ids['lu-site']}/").json()
            self.check_registers(site, start, time.monotonic(), "quiescent")
        except Unknown as e:
            log("quiescent check: a read failed", error=str(e))
        log("quiescent check: done")

    def stable(self, message: str, fn) -> None:
        """Assert fn() returns no errors. A request that timed out may still
        land after faults stop, so only a mismatch that persists across reads
        a few seconds apart counts."""
        errs = fn()
        for _ in range(3):
            if not errs:
                break
            time.sleep(3)
            errs = fn()
        always(not errs, message, {"errors": errs[:8]})

    def tree_errors(self) -> list[dict]:
        pf = list_all(0, "/api/ipam/prefixes/", {"vrf_id": self.ids["vrf_tree"]})
        errs = prefix_hierarchy_errors(pf)
        if errs:
            errs.append({"tree": sorted((p["id"], p["prefix"], p["_depth"], p["children"]) for p in pf)})
            errs.append({"change_log": change_log(0, "ipam.prefix", [p["id"] for p in pf])[-40:]})
            log("prefix hierarchy mismatch", errors=errs)
        return errs

    def cable_errors(self) -> list[dict]:
        ifaces = {i["id"]: i for dev in self.ids["cnt"]
                  for i in list_all(0, "/api/dcim/interfaces/", {"device_id": dev})}
        cables = list_all(0, "/api/dcim/cables/", {"device_id": self.ids["cnt"]})
        sometimes(len(cables) >= 2, "two or more cables are connected at once", {"n": len(cables)})
        out, ends = [], {}
        for c in cables:
            a = [t["object_id"] for t in c["a_terminations"] if t["object_type"] == "dcim.interface"]
            b = [t["object_id"] for t in c["b_terminations"] if t["object_type"] == "dcim.interface"]
            for i in a + b:
                ends.setdefault(i, []).append(c["id"])
            if len(a) == 1 and len(b) == 1 and a[0] in ifaces and b[0] in ifaces:
                for x, y in ((a[0], b[0]), (b[0], a[0])):
                    peers = [e["id"] for e in (ifaces[x].get("connected_endpoints") or [])]
                    if peers != [y]:
                        out.append({"cable": c["id"], "interface": x, "connected_endpoints": peers,
                                    "expected": [y]})
        for i, iface in ifaces.items():
            cab = (iface.get("cable") or {}).get("id")
            want = ends.get(i, [])
            if len(want) > 1 or (cab is not None and [cab] != want) or (cab is None and want):
                out.append({"interface": i, "cable_field": cab, "cables_terminating_here": want})
        return out

    def counter_errors(self) -> list[dict]:
        out = []
        for dev in self.ids["cnt"]:
            d = call(0, "GET", f"/api/dcim/devices/{dev}/").json()
            n = len(list_all(0, "/api/dcim/interfaces/", {"device_id": dev, "brief": 1}))
            if d["interface_count"] != n:
                out.append({"device": d["name"], "interface_count": d["interface_count"],
                            "interfaces": n})
        return out

    def durability(self) -> None:
        devs = {d["id"] for d in list_all(0, "/api/dcim/devices/", {"rack_id": self.ids["rack"]})}
        ips = {i["id"] for i in list_all(0, "/api/ipam/ip-addresses/", {})}
        with self.m.lock:
            lost = [t.id for t in self.m.devices.values() if t.live and t.id not in devs]
            lost += [t.id for t in list(self.m.alloc_ips.values()) + list(self.m.uniq_ips.values())
                     if t.live and t.id not in ips]
            back = sorted((self.m.deleted["device"] & devs) | (self.m.deleted["ip"] & ips))
        always(not lost, "acknowledged creates survive once faults stop", {"lost": lost[:10]})
        always(not back, "acknowledged deletes stay deleted", {"returned": back[:10]})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_setup() -> dict:
    for node in range(len(URLS)):
        wait_until(f"{NODES[node]} answers", lambda n=node: node_up(n))
    AUTH["header"] = wait_until("API token", provision_token)
    ids = wait_until("admin setup", admin_setup)
    wait_until("every node serves the API", lambda: wait_all_nodes(time.monotonic() + 5))
    log("setup complete", ids=ids)
    setup_complete({"nodes": NODES})
    return ids


@hegel.main(phases=[hegel.Phase.generate])
def workload(tc: hegel.TestCase) -> None:
    model = Model(IDS)
    hegel.run_state_machine(tc, NetBox(model), steps=2**63 - 1,
                            min_concurrency=2, max_concurrency=6)


if __name__ == "__main__":
    IDS = run_setup()
    while not os.path.exists("/workload-active"):
        time.sleep(0.1)
    with open("/timeline-ready", "w"):
        pass
    reachable("the workload starts", {})
    workload()
    sys.exit(0)
