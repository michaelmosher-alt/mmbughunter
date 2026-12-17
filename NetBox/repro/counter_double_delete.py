"""Concurrent DELETEs of the same interface, on two NetBox nodes: does Device.interface_count drift?"""
import sys, threading, time, requests, json
sys.path.insert(0, "/tmp"); import nw
for n in range(2): nw.wait_until("node", lambda n=n: nw.node_up(n))
nw.AUTH["header"] = nw.provision_token()
H = {"Authorization": nw.AUTH["header"]}
U = nw.URLS
ids = nw.admin_setup()
s = requests.get(f"{U[0]}/api/dcim/sites/?slug=s1", headers=H).json()["results"][0]["id"]
dev = requests.post(f"{U[0]}/api/dcim/devices/", headers=H, json={"name": f"ctr-{int(time.time())}", "site": s, "role": ids["role"], "device_type": ids["dtypes"]["dt-1u"]["id"]}).json()["id"]
statuses = {}
for i in range(20):
    iface = requests.post(f"{U[0]}/api/dcim/interfaces/", headers=H, json={"device": dev, "name": f"e{i}", "type": "1000base-t"}).json()["id"]
    res = [None, None]
    def d(k): res[k] = requests.delete(f"{U[k]}/api/dcim/interfaces/{iface}/", headers=H).status_code
    ts = [threading.Thread(target=d, args=(k,)) for k in (0, 1)]
    [t.start() for t in ts]; [t.join() for t in ts]
    statuses[str(sorted(res))] = statuses.get(str(sorted(res)), 0) + 1
cnt = requests.get(f"{U[0]}/api/dcim/devices/{dev}/", headers=H).json()["interface_count"]
real = requests.get(f"{U[0]}/api/dcim/interfaces/?device_id={dev}", headers=H).json()["count"]
print(json.dumps({"delete_status_pairs": statuses, "interface_count": cnt, "actual_interfaces": real}))
