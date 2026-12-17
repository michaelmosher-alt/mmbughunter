"""Concurrent prefix creates and deletes in one nested tree, on two NetBox nodes.
Two findings: PostgreSQL detects deadlocks (NetBox answers HTTP 500), and the
cached Prefix._depth / children counts no longer match the tree."""
import sys, threading, json, random, requests
sys.path.insert(0, "/tmp"); import nw
for n in range(2): nw.wait_until("node", lambda n=n: nw.node_up(n))
nw.AUTH["header"] = nw.provision_token()
H = {"Authorization": nw.AUTH["header"]}
U = nw.URLS
vrf = requests.post(f"{U[0]}/api/ipam/vrfs/", headers=H, json={"name": f"dl-{random.randrange(1<<30)}"}).json()["id"]
nets = ["10.200.0.0/16", "10.200.0.0/20", "10.200.0.0/22", "10.200.4.0/22", "10.200.0.0/24", "10.200.1.0/24"]
errors, lock = [], threading.Lock()
def worker(k):
    rnd = random.Random(k)
    mine = []
    for _ in range(60):
        roll = rnd.random()
        if mine and roll < 0.35:
            r = requests.delete(f"{U[k % 2]}/api/ipam/prefixes/{mine.pop()}/", headers=H)
        elif mine and roll < 0.6:
            r = requests.patch(f"{U[k % 2]}/api/ipam/prefixes/{rnd.choice(mine)}/", headers=H,
                               json={"prefix": rnd.choice(nets)})
        else:
            r = requests.post(f"{U[k % 2]}/api/ipam/prefixes/", headers=H, json={"prefix": rnd.choice(nets), "vrf": vrf})
            if r.status_code == 201: mine.append(r.json()["id"])
        if r.status_code >= 500:
            with lock: errors.append(r.json().get("error", "")[:120])
ts = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
[t.start() for t in ts]; [t.join() for t in ts]
import ipaddress
pf = requests.get(f"{U[0]}/api/ipam/prefixes/?vrf_id={vrf}&limit=1000", headers=H).json()["results"]
nets = [(p, ipaddress.ip_network(p["prefix"])) for p in pf]
wrong = []
for p, n in nets:
    depth = len({str(m) for _, m in nets if m != n and n.subnet_of(m)})
    children = sum(1 for _, m in nets if m != n and m.subnet_of(n))
    if (p["_depth"], p["children"]) != (depth, children):
        wrong.append({"prefix": p["prefix"], "_depth": p["_depth"], "expected_depth": depth,
                      "children": p["children"], "expected_children": children})
print(json.dumps({"http_500s": len(errors), "deadlocks": sum("deadlock" in e for e in errors),
                  "sample_500": errors[:1], "prefixes": len(pf), "wrong_cached_hierarchy": wrong}))
