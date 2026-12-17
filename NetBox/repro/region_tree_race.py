"""Bursts of concurrent region moves (reparenting) across two NetBox nodes.
NetBox keeps each region's ltree path (and so its _depth) in database
triggers that take per-tree advisory locks. After each burst, compare every
region's _depth with the depth of its parent chain."""
import sys, threading, json, random, time, requests
sys.path.insert(0, "/tmp"); import nw
for n in range(2): nw.wait_until("node", lambda n=n: nw.node_up(n))
nw.AUTH["header"] = nw.provision_token()
H = {"Authorization": nw.AUTH["header"]}; U = nw.URLS
tag = random.randrange(1 << 30)
regs = [requests.post(f"{U[0]}/api/dcim/regions/", headers=H, json={"name": f"rt-{tag}-{i}", "slug": f"rt-{tag}-{i}"}).json()["id"] for i in range(5)]
rnd = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
statuses, bad_bursts, sample = {}, 0, None
for burst in range(int(sys.argv[2]) if len(sys.argv) > 2 else 60):
    moves = [(rnd.choice(regs), rnd.choice([None] + regs), k % 2) for k in range(7)]
    bar = threading.Barrier(len(moves))
    def move(r, p, node):
        bar.wait()
        s = requests.patch(f"{U[node]}/api/dcim/regions/{r}/", headers=H, json={"parent": p}).status_code
        statuses[s] = statuses.get(s, 0) + 1
    ts = [threading.Thread(target=move, args=m) for m in moves]
    [t.start() for t in ts]; [t.join() for t in ts]
    rs = {r["id"]: r for r in requests.get(f"{U[0]}/api/dcim/regions/?id={'&id='.join(map(str, regs))}&limit=100", headers=H).json()["results"]}
    errs = []
    for r in rs.values():
        d, cur, seen = 0, r, set()
        while cur.get("parent") and cur["id"] not in seen:
            seen.add(cur["id"]); cur = rs[cur["parent"]["id"]]; d += 1
        if cur.get("parent"):
            errs.append({"region": r["name"], "error": "cycle"})
        elif r["_depth"] != d:
            errs.append({"region": r["name"], "_depth": r["_depth"], "parent_chain_depth": d})
    if errs:
        bad_bursts += 1; sample = sample or errs
        for r in regs:  # reset to roots so later bursts start clean
            requests.patch(f"{U[0]}/api/dcim/regions/{r}/", headers=H, json={"parent": None})
print(json.dumps({"bursts": burst + 1, "status_counts": statuses, "bursts_leaving_bad_tree": bad_bursts, "sample": sample}))
