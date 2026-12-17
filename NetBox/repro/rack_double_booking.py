"""Two concurrent requests, on two NetBox nodes, place two devices at the same
rack unit. NetBox's Device.clean() checks the rack for free units, but no
lock or database constraint backs the check, so both can succeed."""
import sys, threading, json, random, requests
sys.path.insert(0, "/tmp"); import nw
for n in range(2): nw.wait_until("node", lambda n=n: nw.node_up(n))
nw.AUTH["header"] = nw.provision_token()
H = {"Authorization": nw.AUTH["header"]}
U = nw.URLS
ids = nw.admin_setup()
tag = random.randrange(1 << 30)
rack = requests.post(f"{U[0]}/api/dcim/racks/", headers=H, json={"name": f"dbl-{tag}", "site": ids["site"], "status": "active", "u_height": 42}).json()["id"]
# Each round, on two nodes at once: a full-depth device at the front of U(u)
# and a half-depth device at the rear of U(u). A full-depth device fills both
# faces, so NetBox must reject one of them.
both = 0
SCENARIO = sys.argv[1] if len(sys.argv) > 1 else "depth"
ROUNDS = 40 if SCENARIO == "depth" else 20
for u in range(1, ROUNDS + 1):
    res = [None, None]
    bar = threading.Barrier(2)
    def place(k):
        dt, face = (("dt-1u", "front"), ("dt-half", "rear"))[k]
        pos = u
        if SCENARIO == "span":  # a 2U device at U(2u-1) and a 1U device at U(2u), same face
            dt, face, pos = (("dt-2u", "front", 2 * u - 1), ("dt-1u", "front", 2 * u))[k]
        bar.wait()
        res[k] = requests.post(f"{U[k]}/api/dcim/devices/", headers=H, json={
            "name": f"dbl-{tag}-{u}-{k}", "device_type": ids["dtypes"][dt]["id"], "role": ids["role"],
            "site": ids["site"], "rack": rack, "position": pos, "face": face}).status_code
    ts = [threading.Thread(target=place, args=(k,)) for k in (0, 1)]
    [t.start() for t in ts]; [t.join() for t in ts]
    both += res == [201, 201]
devs = requests.get(f"{U[0]}/api/dcim/devices/?rack_id={rack}&limit=1000", headers=H).json()["results"]
by_u = {}
for d in devs:
    by_u.setdefault(float(d["position"]), []).append(d["name"])
    if d["device_type"]["id"] == ids["dtypes"]["dt-2u"]["id"]:
        by_u.setdefault(float(d["position"]) + 1, []).append(d["name"])
print(json.dumps({"scenario": SCENARIO, "attempts": ROUNDS, "both_acknowledged": both,
                  "double_booked_units": {k: v for k, v in by_u.items() if len(v) > 1}}))
