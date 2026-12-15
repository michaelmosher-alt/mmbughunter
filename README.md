# Cilium v1.20.5 identity allocator: Antithesis findings

Deterministic simulation testing of Cilium's kvstore-backed security-identity allocator
(`pkg/allocator`, `pkg/kvstore/allocator`, `pkg/kvstore`) against a 3-node etcd 3.6 cluster,
with Antithesis injecting node kills, stops, pauses and network partitions into etcd.

> Status: preliminary. Findings come from two 30-minute runs and haven't been reported upstream.

## Summary

| # | Finding | Impact | Status |
|---|---------|--------|--------|
| 1 | A leaked etcd distributed lock permanently blocks identity allocation for a label set | High | Confirmed in code. Frequent with 3 s timeouts, not seen with 30 s |
| 2 | The same labels get two live identities that persist | Medium | Confirmed with agent-like settings |
| 3 | An error message prints `%!w(<nil>)` | Low | Confirmed |

The security-critical guarantee held: **different labels never shared an identity** (about 1.6k
checks in run 1, 0 failures).

Run `271375dcbc610dee54b256cc89cc297e-69-2` (basic_test, 24 compute hours, high_availability faults).
Run 1 completed (35 min). Run 2 `6ec90fb614f6dfdb1107f6af5bf41265-69-2` was read at about 20 minutes. Evidence is in [`evidence/`](evidence/).

## 1. Leaked etcd distributed lock permanently blocks identity allocation (HIGH, confirmed)

**What happens:** once faults stop and etcd is healthy (all 3 members at raft term 11 and the
same index, a leader elected), agents 0, 1 and 2 still time out on every `Allocate` for
`app=svc0` for the whole 60-second recovery window. In the run: property
"every agent can allocate identities after faults stop", 51 failing examples.

**Evidence, at moment (6310374851325116980, 173.88):**
`cilium/state/identities/v1/locks/k8s:app=svc0;.../1867a27b5da59a0e` (create_rev 583) and the
same lease's lock on `svc7` (create_rev 613) are still present. Lease `1867a27b5da59a0e` is
alive (in `etcdctl lease list`): one agent's lock-session lease, kept alive by the agent.
Earlier allocations of those keys logged "Ongoing key allocation has been cancelled ...
context deadline exceeded" during network faults.

**Root cause (from code):**
- `kvstore.(*etcdClient).LockPath` (`pkg/kvstore/etcd.go:619`) calls etcd
  `concurrency.Mutex.Lock`.
- `Mutex.tryAcquire` puts the waiter key `<prefix>/<leaseID>` under the session lease in a Txn.
- If that Txn commits on the server but the client gets an error (deadline or a lost
  response), `Lock` returns the error without deleting the key.
- `LockPath` only calls `CancelIfExpired`, which does nothing while the lease is alive.
- Cilium reuses one long-lived session lease for its locks (`lockLeaseManager`), so the
  orphaned key outlives the failed call. Any other agent locking the same path waits on
  it until that agent restarts or its lease expires.
- The local `RunLockGC` only clears in-process locks, never the etcd key.

**Impact:** pods with those labels on other nodes can't get a security identity, so endpoint
regeneration stalls cluster-wide for that label set until the holding agent restarts.

**Run 2 update:** with 30 s allocation timeouts, the after-faults check had 0 failures in 864
checks at about 20 minutes. The leak needs a lock attempt whose outcome is ambiguous, which a
3 s deadline makes common and agent-like timeouts make rare. I still rate it a real defect
(nothing cleans up the orphaned key), but its frequency in production is unproven.

**Caveat:** run 1's driver uses a 3 s per-operation deadline, much shorter than an agent's, which
makes the ambiguous Txn far more likely. A lost gRPC response alone triggers the same path,
so it should happen in production too, though less often. Not yet tested with agent-like
timeouts.

**Repro:** [`repro/repro-lock-leak.sh`](repro/repro-lock-leak.sh) replays the exact moment deterministically and prints
the held lock keys and live leases. Log: `evidence/quiescent.log.gz`, etcd state:
[`evidence/exec-quiescent.txt`](evidence/exec-quiescent.txt).

## 2. The same labels get two live identities that persist (MEDIUM, confirmed in run 2)

Run 2 `6ec90fb614f6dfdb1107f6af5bf41265-69-2` enabled local key sync (30 s), master key
protection, and 30 s allocation timeouts, as agents use. The property still failed: 45 failing
examples at about 20 of 30 minutes.

**Evidence, at moment (5839465194551504181, 126.77):** etcd holds two master keys for
`app=svc1`, `/id/278` (create_rev 101) and `/id/273` (create_rev 113). Each has live value
keys: agent0 and agent3 point to 273, agent2 to 278. No lease had expired for these keys,
so this is not the lease-loss path.

**Root cause (from `lockedAllocate`, `pkg/allocator/allocator.go`):**
- An agent creates master key `/id/278` under the per-key lock. Then its value key write
  (`AcquireReference`) fails or times out under faults.
- The code leaks the master key on purpose ("The garbage collector will release it again").
- The next agent's checks under the lock (`GetIfLocked`, `GetNoCache`) only list *value*
  keys, so they don't see 278, and that agent creates a second master key, 273.
- Meanwhile, agents whose local cache watched `/id/278` arrive take the cache-first path, reuse
  278, and create a value key for it. The orphan is now in use, so the operator's GC
  never reclaims it.
- The two identities persist for as long as either is referenced.

**Impact:** the same pods get different numeric identities on different nodes. Policy is
computed from labels, so it isn't a policy bypass. It does waste identity space, which is
finite (65k per cluster), give Hubble/flow logs and identity-based tooling inconsistent IDs,
and double policy-map entries.

**Repro:** [`repro/repro-duplicate-identity.sh`](repro/repro-duplicate-identity.sh). Logs: `evidence/v2-same-labels.log.gz`,
[`evidence/exec-v2-same.txt`](evidence/exec-v2-same.txt).

## 3. Error message prints `%!w(<nil>)` (LOW, confirmed)

`pkg/kvstore/allocator/allocator.go:126` and `:139` wrap `err` with `%w` when `CreateOnly`
returns `success=false, err=nil`. Seen in the run:
`unable to create master key 'cilium/state/identities/v1/id/264': %!w(<nil>)`.
Cosmetic, but it hides that the real reason was "ID already taken".

## Not a Cilium finding

- **etcd containers exit with code 2** (118 to 137 times each). They follow injected node kills,
  stops and partitions. I haven't confirmed whether they're the fault mechanism or an etcd crash.
  They aren't Cilium code.

## Guarantees that held, so far

- Different labels never shared an identity: 802 checks, 0 failures. This is the security-critical one.
- IDs stayed in range.
- Repeat allocations were stable.
- Cache lookups by ID never returned the wrong labels.

Final in run 1, which completed: all four passed, with 1.6k to 1.7k checks each.

## The workload

| Path | What it is |
|------|------------|
| [`workload/driver/main.go`](workload/driver/main.go) | [hegel](https://hegel.dev) driver. It goes in a Cilium v1.20.5 checkout at `antithesis/driver/` |
| [`workload/config/docker-compose.yaml`](workload/config/docker-compose.yaml) | etcd1..3 plus the fault-excluded `driver` |
| [`workload/build.sh`](workload/build.sh) | Builds the coverage-instrumented driver and the images |

The driver runs four simulated agents, each with its own etcd client and allocator. They
allocate, release and look up identities for 12 label sets competing for 25 IDs. Run 2 also
enabled master key protection, local key sync (30 s) and 30 s allocation timeouts, as agents
in kvstore mode use them.

### Guarantees checked (Always assertions)

1. Agents holding the same labels have the same identity.
2. Agents holding different labels never share an identity.
3. An agent's repeated allocation returns the identity it holds.
4. An identity held by an agent resolves to its labels on every agent.
5. Allocated identities stay in the configured range.
6. Every agent can allocate identities after faults stop (quiescent check).

### Build

```sh
git clone --depth 1 --branch v1.20.5 https://github.com/cilium/cilium.git src
mkdir -p src/antithesis/driver && cp workload/driver/main.go src/antithesis/driver/
(cd src && go get hegel.dev/go/hegel@v0.11.1 github.com/antithesishq/antithesis-sdk-go@v0.9.0 && go mod vendor)
# then lay out driver/ and config/ beside src/ as in this repo, and run build.sh
```

The repro scripts replay the recorded failing moments with
[`snouty`](https://github.com/antithesishq/snouty). They need access to the Antithesis tenant
that ran them.
