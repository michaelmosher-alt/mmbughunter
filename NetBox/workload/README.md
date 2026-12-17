# NetBox Antithesis workload

Tests [NetBox](https://github.com/netbox-community/netbox) `v4.7.7` (the latest release), built
unmodified from the release tag, under Antithesis fault injection.

## Deployment (`config/docker-compose.yaml`)

| Container | What it is | Faulted |
|---|---|---|
| `postgres` | PostgreSQL 17, with NetBox's migrated schema restored on first boot (`postgres/`) | yes |
| `redis` | Redis 7 with AOF persistence (RQ tasks and cache) | yes |
| `migrate` | oneshot: `manage.py migrate` (a no-op on the restored schema) and the `admin` user | exits before faults |
| `netbox1`, `netbox2` | two NetBox API nodes (gunicorn, 2 workers × 4 threads) on the same database | yes |
| `worker` | NetBox RQ worker | yes |
| `driver` | the hegel workload (`driver/netbox_workload.py`) | no (`--fault-exclusions '^driver$'`) |

NetBox's Python code is instrumented through the Antithesis Python SDK: `configuration.py`
imports `antithesis`, and `/opt/netbox/netbox` is cataloged at `/opt/antithesis/catalog/netbox`.
The driver is cataloged the same way.

Orchestration is Docker Compose. No patterns are adopted: NetBox has no stateful client library
(the driver speaks REST itself), and every check reads state through the API.

## The driver

A hegel concurrent state machine (2–6 workers) that sends every request to a drawn node,
`netbox1` or `netbox2`, so concurrent requests race through two independent app servers.
Timeouts, connection errors and 5xx responses are recorded as unknown outcomes.

Run setup creates the fixed objects (site, rack `rack-a` of 8U, device types 1U/2U full depth and
1U half depth, two counter devices, VRFs `alloc`, `uniq` (enforce_unique) and `tree`, a /28 IP
pool, a /24 prefix container, five regions, and two sites for the update checks).

| Rule | What it does |
|---|---|
| `alloc_ip` / `release_ip` | `POST prefixes/{pool}/available-ips/` (1–3 at once) on a /28, and delete them |
| `alloc_prefix` / `release_prefix` | `POST prefixes/{container}/available-prefixes/` (/25–/28), and delete them |
| `create_uniq_ip` / `delete_uniq_ip` | create one of 3 addresses in the enforce_unique VRF |
| `place_device` / `move_device` / `remove_device` | place a device at a drawn U and face in the 8U rack, move it, delete it |
| `create_ifaces` / `move_iface` / `delete_ifaces` | create (bulk), move between devices, delete (single or bulk) interfaces |
| `connect_cable` / `delete_cable` | cable two of the workload's interfaces together, and remove cables |
| `create_tree_prefix` / `change_tree_prefix` / `delete_tree_prefix` | build and reshape a nested prefix tree from 8 candidates |
| `move_region` | reparent one of 5 regions (or make it a root) |
| `conditional_patch` | GET a site's ETag, then PATCH it with `If-Match` |
| `field_patch` / `field_read` | PATCH `description` or `comments` of one site, read it back |
| `audit` | one-query snapshot checks of the rack, the unique VRF and the allocation pools |
| `quiescent` (sampled invariant) | stops faults with `$ANTITHESIS_STOP_FAULTS 180`, waits up to 120 s for both nodes, then runs every check below |

### Properties

| Property | Kind |
|---|---|
| available-ips never hands out an address that is already allocated | at acknowledgement |
| available-prefixes never hands out a prefix overlapping an allocated one | at acknowledgement |
| the allocation VRF never holds two copies of one address | snapshot |
| prefixes allocated from one container never overlap | snapshot |
| an enforce_unique VRF never holds two copies of one address | snapshot |
| two devices never occupy the same rack units on the same face | snapshot |
| a conditional PATCH succeeds at most once per ETag | at acknowledgement |
| a PATCH of one field never reverts another field's acknowledged update | every read |
| cached interface counts match the interfaces once faults stop | quiescent |
| prefix _depth and children match the prefix tree once faults stop | quiescent |
| region _depth matches the parent chain, with no cycles, once faults stop | quiescent |
| interface cable fields and traced paths match the cables once faults stop | quiescent |
| NetBox never answers HTTP 500 DoesNotExist for a request that raced a delete | every response |
| NetBox never answers HTTP 500 because its own writes deadlock | every response |
| acknowledged creates survive / acknowledged deletes stay deleted | quiescent |
| NetBox serves requests on every node once faults stop | quiescent |

Rack-overlap and prefix-tree failures attach the objects involved and NetBox's own change log
(`/api/core/object-changes/`) to the assertion details.

"Snapshot" checks read one list endpoint in a single page, which is one SQL query, so they are
valid at any moment. Quiescent checks for cached values re-read up to 3 times, 3 s apart, so a
request that timed out but is still running can't cause a false failure.

### Dimensions

Drawn by the driver per request: the node, the device type, rack position and face, the address,
prefix length, prefix candidate, region parent, the field to update, and bulk vs single requests.
Fixed by the deployment: 2 API nodes, 1 database, rack height 8U, pool sizes (/28, /24).

## Running it

```sh
scripts/build.sh                 # build netbox-antithesis, netbox-postgres, netbox-driver
scripts/local-run.sh 300         # local loop: 5 minutes, prints assertions that would fail
scripts/launch.sh 24 "desc"      # validate and launch a 24-compute-hour run
scripts/make-schema-dump.sh      # regenerate postgres/netbox-schema.sql.gz after a NetBox upgrade
```

Local runs name the driver container `netbox-driver` (`config/docker-compose.coverage.yaml`) so
it can't clash with other projects' `driver` containers.

## Known limitations

- **Pausing faults.** hegel's `pause_faults=True` runs `$ANTITHESIS_FAULT_CONTROL`, which only
  test commands get. The driver is the container's main process, so the quiescent check calls
  `$ANTITHESIS_STOP_FAULTS` itself; "a quiescent check stops faults" confirms it in a run.
- **Cold workers.** The quiescent check also runs before the first round, right after timeline
  setup. A node that served almost no setup traffic can then need more than 120 s to answer under
  coverage instrumentation, which fails the recovery property without a NetBox bug. Warm every
  gunicorn worker during setup, and skip the initial check, before relying on that property.
- **Late requests.** `Jammed` network faults can hold a request for longer than the 60 s
  ambiguity window and deliver it when faults stop. The lost-update register then sees a value it
  had pruned. Keep writes with unknown outcomes for the whole timeline, or until a quiescent check
  has passed, before trusting that property.
- `scripts/launch.sh` takes the tier as its third argument (`standard`, `fast` or `turbo`).
