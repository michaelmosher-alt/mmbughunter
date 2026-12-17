# NetBox: Antithesis findings

Deterministic simulation testing of [netbox-community/netbox](https://github.com/netbox-community/netbox)
at `v4.7.7`, the latest release (published 2026-12-08), built unmodified from the release tag. The
system under test is NetBox's REST API in its standard horizontally scaled shape: two API nodes
(gunicorn) and an RQ worker over one PostgreSQL 17 and one Redis, with clients sending requests to
both nodes at once.

> Status: preliminary. The findings come from four Antithesis runs (259.9 compute hours,
> 2026-12-17) and from local repros. They haven't been reported upstream.

## Summary

All seven findings are concurrency bugs: two requests that touch related rows at the same time.
Five of them reproduce locally with no fault injection at all, using only two NetBox nodes and
simultaneous requests.

| # | Finding | Impact | Status |
|---|---------|--------|--------|
| 1 | Two devices placed at the same time both land in the same rack unit | High | Confirmed in every run (176 counterexamples in the long run), with a deterministic repro (40/40 and 20/20) |
| 2 | Concurrent deletes of one component both succeed and decrement the device's cached count twice, which can go negative | Medium | Confirmed in every run (120 in the long run), with a repro (`interface_count` = -4 with 0 interfaces) |
| 3 | Region trees (new ltree code): a region's stored depth stops matching its parent chain after concurrent moves | Medium | Found only in the long run (32 counterexamples). Not reproduced locally |
| 4 | Cached prefix hierarchy (`_depth`, `children`) drifts from the real prefix tree | Medium-low | Confirmed in every run (47 in the long run). Not reproduced locally |
| 5 | Concurrent prefix writes deadlock in PostgreSQL, and NetBox answers HTTP 500 | Medium-low | Confirmed in every run (573 in the long run), with a repro |
| 6 | A PATCH that races a DELETE commits, then answers HTTP 500 `DoesNotExist` | Low-medium | Confirmed in every run (654 in the long run), with a repro (7–10 of 30) |
| 7 | Conflicts NetBox detects correctly ("please retry", unique constraint) are returned as HTTP 500, not 4xx | Low | Seen in run logs; part of #1 and #3 |

These guarantees held across every run, with about 900 to 1,400 checks each in the long run and no
failures:

- The available-IPs and available-prefixes endpoints never hand out an address or prefix that is already allocated, and never overlap.
- A VRF with `enforce_unique` never holds two copies of an address.
- A conditional PATCH (`If-Match`) succeeds at most once per ETag.
- Acknowledged creates survive, and acknowledged deletes stay deleted, once faults stop.
- Interface `cable` fields and traced paths (`connected_endpoints`) match the cables once faults stop.
- Region trees never form a cycle. NetBox correctly rejects cyclic and concurrently conflicting moves; see #3 and #7 for the cases it gets wrong.

### Runs

| Run | Compute hours | Notes |
|---|---|---|
| `fe52e00edcd5e42c57a46435139878df-70-0` | 12.2 | first short run (NetBox code not yet instrumented) |
| `331ad530f50026a23cd951ac67d3a4fc-70-0` | 24.1 | NetBox instrumented (46,697 locations); every workload check green except SUT bugs |
| `438a39ebc52897924b18eb00682a7ad1-70-0` | 48.9 | long run, cancelled after 35 min: its quiescent checks didn't actually pause faults (harness bug, fixed) |
| `93a2b44b6bbd511db66aaf69ffd1e67f-70-0` | 174.7 | long run, 1 h 57 min on the `fast` tier, with cables and working quiescent checks |

All runs used `basic_test` with `--fault-tolerance high_availability` (node kills and stops,
partitions, clogs, pauses, throttling, clock jitter) and the driver excluded from faults.
Per-run property tables are in [`evidence/`](evidence/), with sample counterexamples in
`evidence/run*-counterexamples.ndjson`. Repros are in [`repro/`](repro/); see
[`repro/README.md`](repro/README.md) for how to run them. The workload is in
[`workload/`](workload/), with its own [README](workload/README.md).

## 1. Concurrent placements double-book rack units (HIGH)

**What happens:** two devices created or moved at the same time, on different NetBox nodes, both
succeed even though they occupy the same rack unit. Each request alone is rejected with
`U3.0 is already occupied`.

```text
$ repro/rack_double_booking.py depth   # full-depth device at the front + half-depth device at the rear of the same U
{"scenario": "depth", "attempts": 40, "both_acknowledged": 40, "units_double_booked": 40}
$ repro/rack_double_booking.py span    # 2U device at U(n) + 1U device at U(n+1), same face
{"scenario": "span", "attempts": 20, "both_acknowledged": 20, "units_double_booked": 20}
```

**In the runs:** the property "two devices never occupy the same rack units on the same face"
failed in every run. In run 2, NetBox's own change log shows the two `create`s both committing
about 100 ms apart, on different nodes:

```text
rk-25  id 5  create  front  U3  full depth   17:41:54.3436
rk-23  id 6  create  rear   U3  half depth   17:41:54.4447   <- validated before rk-25 committed
```

**Root cause:** rack space is checked only in Python, in `Device.clean()`
(`dcim/models/devices.py:918`, `self.rack.get_available_units(...)`), with no lock on the rack.
The only database backstop is `dcim_device_unique_rack_position_face`, a unique constraint on
`(rack, position, face)`. It blocks two devices at the *exact* same position and face, but not a
full-depth device (which fills both faces) against a device on the other face, nor a multi-U device
against one in its upper units. When the constraint does catch a race (same position and face),
the `IntegrityError` surfaces as HTTP 500 (finding #7).

**Impact:** NetBox is a source of truth for physical capacity. Any automation that places
devices in parallel, such as provisioning pipelines or bulk imports through the API from several
workers, can silently record two devices in one slot. That breaks elevation views, capacity
reports and anything that trusts `get_available_units`.

**Possible fix:** lock the rack row (`select_for_update`) for the validation and save of a
device placed in it, or enforce occupancy in the database (for example, an exclusion constraint
over a unit range and face set).

## 2. Concurrent deletes double-decrement cached counters (MEDIUM)

**What happens:** two DELETEs of the same interface, sent at the same time to two nodes, both
return `204 No Content`, and the parent device's `interface_count` is decremented twice.

```text
$ repro/counter_double_delete.py
{"delete_status_pairs": {"[204, 204]": 19, "[204, 404]": 1}, "interface_count": -4, "actual_interfaces": 0}
```

**In the runs:** "cached interface counts match the interfaces once faults stop" failed in
every run, with values such as `interface_count: -1` with 0 interfaces, and `6` with 8. The
check re-reads 3 times, 3 s apart, with faults stopped, so only a persistent mismatch counts.

**Root cause:** `utilities/counters.py`. `pre_delete_receiver` (line 89) guards against
double-counting by checking that the row still exists (line 103), and `post_delete_receiver`
(line 120) then decrements with `F(counter) - 1`. Both concurrent transactions see the row in
`pre_delete` before either commits, and both run `DELETE` (the second affects 0 rows once the
first commits). Then both decrement. The same code backs every `CounterCacheField` in NetBox: the
per-device counts of every component type (console, power, interface, front/rear port, device
bay, module bay, inventory item, cooling), the matching device-type template counts, device
counts, and the virtual-machine interface and disk counts. It was only exercised here through
interfaces.

**Impact:** wrong counts in the UI, API and filters (for example `interface_count`), which drift
further with every retried or duplicated delete. Clients that retry a timed-out DELETE are enough
to trigger it. `manage.py calculate_cached_counts` repairs the data.

## 3. Region tree depth drifts after concurrent moves (MEDIUM, Antithesis only)

**What happens:** after a burst of concurrent region moves on both nodes, a region's stored
depth (`_depth`, derived from its trigger-maintained ltree `path`) no longer matches its
`parent` chain.

**In the run:** found only in the long run, at its deepest timelines: "region _depth matches the
parent chain, with no cycles, once faults stop" failed 32 times, all variants of one state:

```json
{"_depth": 2, "expected_depth": 3, "id": 2, "name": "reg-1"}
```

In timeline `-7135372628420432778`, 7 region PATCHes landed within 0.27 s across both nodes
(`evidence/run4-quiescent-burst-excerpt.txt`). No region write landed in the next 9.5 s, yet the
tree stayed inconsistent through three re-reads with faults stopped. Every committed transaction
should leave the tree consistent, so this is a stale `path`, not a read in flight.

**Likely cause (hypothesis):** the ltree triggers (`utilities/ltree.py`, `_LOCK_TREE_ROOTS_SQL`)
serialize writes with advisory locks keyed on the tree root(s), which they read from the rows'
current paths *before* taking the lock. If a concurrent move changes which tree a root belongs
to in between, two moves lock different keys and don't serialize. That is the case the code's
comment says "can never miss a row". A local burst repro (`repro/region_tree_race.py`, 60 bursts,
420 moves) didn't reproduce it, so confirming it needs a debugging session at the failing moment.

**Impact:** NetBox 4.x moved trees (regions, site groups, locations, tenant groups, ...) from MPTT
to ltree specifically to make concurrent writes safe. Wrong paths affect depth, ordering and
descendant queries (`get_descendants`, filtering by `region_id` for sites below a region).

## 4. Cached prefix hierarchy drifts (MEDIUM-LOW, Antithesis only)

**What happens:** `Prefix._depth` and `Prefix.children` (shown as `_depth` and `children` in the
API) stop matching the real containment tree.

**In the runs:** "prefix _depth and children match the prefix tree once faults stop" failed in
every run (47 times in the long run). Examples with the full tree attached:

```text
172.16.4.0/24  _depth 1, expected 0    tree: 172.16.4.0/24, 172.16.1.0/24 x2, 172.16.0.0/22   (nothing contains it)
172.16.0.0/22  children 4, expected 3  (two copies of the /22, both wrong)
```

**Root cause:** the `post_save` and `post_delete` handlers in `ipam/signals.py` (lines 11–28)
recompute `_children` for every parent and `_depth` for every child from the transaction's own
snapshot, then write absolute values with `bulk_update`. There's no lock, so under READ COMMITTED
two concurrent prefix writes in one tree each compute from a snapshot without the other's row,
and the later commit overwrites the earlier one's counts. Local repros
(`repro/prefix_tree.py`) didn't hit the window, but Antithesis did in every run.

**Impact:** wrong depth indentation and child counts in the prefix list, and wrong results for
filters on depth and children. `manage.py rebuild_prefixes` repairs the data.

## 5. Concurrent prefix writes deadlock, answering HTTP 500 (MEDIUM-LOW)

**What happens:** creating, moving and deleting prefixes in one tree from several clients makes
PostgreSQL abort one transaction with `deadlock detected`, and NetBox answers HTTP 500.

```text
$ repro/prefix_tree.py
{"http_500s": 8, "deadlocks": 8, "sample_500": ["deadlock detected\nDETAIL:  Process 541 waits for ShareLock on transaction 4159; blocked by process 543. ..."]}
```

**Root cause:** the same `ipam/signals.py` handlers as #4. Each prefix write `bulk_update`s its
parents' `_children` and then its children's `_depth`. Two writes in one tree update overlapping
rows in different orders: one's parents are the other's children.

**Impact:** ordinary concurrent IPAM automation gets intermittent 500s, and the losing write is
rolled back. A client that doesn't retry on 500 loses it.

## 6. A PATCH that races a DELETE commits, then answers HTTP 500 (LOW-MEDIUM)

**What happens:** a PATCH of an object that another client deletes at the same moment answers
`500 {"error": "Device matching query does not exist.", "exception": "DoesNotExist"}`, even
though the update committed.

```text
$ repro/patch_delete_500.py
{"(204, 500)": 7, "(204, 200)": 23, "body": "{\"error\": \"Device matching query does not exist.\", \"exception\": \"DoesNotExist\", ...}"}
```

**Root cause:** `NetBoxModelViewSet.update()` (`netbox/api/viewsets/__init__.py:385`) commits
the update inside its transaction, then re-reads the object *outside* it, with
`self.get_queryset().get(pk=...)`, to serialize the response. A DELETE that was waiting on the
row lock commits in between, and `.get()` raises. `create()` has the same re-read (line 340).

**Impact:** clients are told a committed write failed. Retrying or compensating logic then acts
on a wrong belief. The fix is to catch `DoesNotExist` and answer 404 (or serialize the instance
already in hand).

## 7. Detected conflicts are returned as HTTP 500 (LOW)

NetBox detects these conflicts correctly but reports them as server errors, so clients can't tell
them from real failures:

- Concurrent region moves: `500 {"error": "['The hierarchy was modified concurrently; please retry.']", "exception": "ValidationError"}`. The ltree code raises a Django `ValidationError` from `save()`, outside serializer validation, so DRF doesn't map it to 400. The same applies to `"Cannot assign self or a descendant as parent."` when the cycle is only visible at save time.
- Concurrent placement at the exact same rack position and face: `500 IntegrityError: duplicate key value violates unique constraint "dcim_device_unique_rack_position_face"`.

These should be 409 Conflict (retryable) or 400.

## Open items and limitations

- **Recovery check at timeline start.** "NetBox serves requests on every node once faults stop"
  failed 39 times in the long run. Every sampled failure is the very first check of a timeline,
  before any fault has been injected. The node that had served almost no setup traffic (`netbox2`)
  took 10–25 s per request for about 2 minutes. This is most likely a cold gunicorn worker under
  Python coverage instrumentation and Antithesis's simulated CPU, not a NetBox bug. The fix for a
  future run is to warm every worker in setup and skip the initial pre-round check.
- **Lost-update check.** "A PATCH of one field never reverts another field's acknowledged update"
  failed twice in the long run. Triage showed a harness artifact: a PATCH the driver had given up
  on more than 60 s earlier was held by a `Jammed` network fault and delivered when faults stopped
  (`evidence/run4-quiescent-burst-excerpt.txt`). NetBox applying a late request is correct, and the
  model's 60 s ambiguity window was too short. In-place concurrent PATCHes never reverted each
  other otherwise, which matches NetBox's row locking in `update()`.
- Findings #3 and #4 have run evidence but no local repro. A debugging session at the failing
  moment (`snouty debug`) would pin down the exact interleaving.
- Not covered: the web UI, GraphQL, webhooks and event rules, scripts, plugins, data sources and
  sync, and change-log completeness.
