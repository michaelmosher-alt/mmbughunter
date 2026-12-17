import sys, threading, time, requests, json
sys.path.insert(0, "/tmp"); import nw
for n in range(2): nw.wait_until("node", lambda n=n: nw.node_up(n))
nw.AUTH["header"] = nw.provision_token()
ids = nw.admin_setup()
H = {"Authorization": nw.AUTH["header"]}
def mk(pos):
    r = requests.post(nw.URLS[0]+"/api/dcim/devices/", headers=H, json={"name": f"race-{pos}-{threading.get_ident()}", "device_type": ids["dtypes"]["dt-1u"]["id"], "role": ids["role"], "site": ids["site"]})
    return r.json()["id"]
seen = {}
for i in range(30):
    d = mk(i)
    out = {}
    t1 = threading.Thread(target=lambda: out.__setitem__("del", requests.delete(f"{nw.URLS[0]}/api/dcim/devices/{d}/", headers=H)))
    t2 = threading.Thread(target=lambda: out.__setitem__("patch", requests.patch(f"{nw.URLS[1]}/api/dcim/devices/{d}/", headers=H, json={"position": None, "description": "x"})))
    t1.start(); t2.start(); t1.join(); t2.join()
    st = (out["del"].status_code, out["patch"].status_code)
    seen[str(st)] = seen.get(str(st), 0) + 1
    if out["patch"].status_code >= 500 and "body" not in seen:
        seen["body"] = out["patch"].text[:800]
print(json.dumps(seen, indent=1))
