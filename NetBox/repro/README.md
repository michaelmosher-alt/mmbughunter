# Repros

Each script runs against a running deployment of the workload (`workload/scripts/local-run.sh`
starts one; containers `netbox1`, `netbox2` on network `netbox_default`). They import the driver
module for its HTTP helpers. Run one in a throwaway container:

```sh
cd NetBox
docker run --rm --network netbox_default \
  -v $PWD/workload/driver/netbox_workload.py:/tmp/nw.py:ro \
  -v $PWD/repro/<script>.py:/tmp/r.py:ro \
  netbox-driver:latest python /tmp/r.py [args]
```

Each prints one JSON line. Results from this machine (2 vCPU, NetBox v4.7.7, no faults) are in
the main README.

| Script | Finding |
|---|---|
| `rack_double_booking.py [depth\|span]` | two devices placed concurrently on two nodes both land in the same rack unit: `depth` = full-depth front vs half-depth rear (40/40), `span` = 2U device vs 1U device in its upper unit (20/20) |
| `counter_double_delete.py` | two concurrent DELETEs of one interface both return 204 and decrement `interface_count` twice |
| `patch_delete_500.py` | a PATCH racing a DELETE of the same device commits, then answers HTTP 500 `DoesNotExist` |
| `prefix_tree.py` | concurrent prefix creates, moves and deletes in one tree deadlock in PostgreSQL (HTTP 500). It also checks the cached `_depth`/`children`, which stayed correct in local runs: that drift was only reproduced in Antithesis |
| `region_tree_race.py [seed] [bursts]` | bursts of 7 concurrent region moves across both nodes, then checks each region's `_depth` against its parent chain. It did not reproduce finding #3 locally (60 bursts); it does show the HTTP 500 "modified concurrently" responses of finding #7 |
