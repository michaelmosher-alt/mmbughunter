// Antithesis driver for Cilium's kvstore-backed identity allocator.
//
// Several simulated Cilium agents, each with its own etcd client, allocate and
// release security identities for a small set of label sets against a 3-node
// etcd cluster while Antithesis injects faults into etcd.
//
// Guarantees checked (security identities back network policy, so a violation
// lets traffic match the wrong policy):
//   - Two agents holding a reference to the same labels have the same identity.
//   - Two agents holding references to different labels never share an identity.
//   - While an agent holds a reference, the kvstore maps the labels to that identity.
//   - An agent's cache never resolves a held identity to different labels.
package main

import (
	"context"
	"fmt"
	"log"
	"log/slog"
	"math"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/antithesishq/antithesis-sdk-go/assert"
	"github.com/antithesishq/antithesis-sdk-go/lifecycle"
	_ "github.com/antithesishq/antithesis-sdk-go/instrumentation"
	"hegel.dev/go/hegel"

	"github.com/cilium/cilium/pkg/allocator"
	"github.com/cilium/cilium/pkg/idpool"
	"github.com/cilium/cilium/pkg/kvstore"
	kvstoreallocator "github.com/cilium/cilium/pkg/kvstore/allocator"
)

const (
	numAgents = 4
	minID     = idpool.ID(256)
	maxID     = idpool.ID(256 + 24)
	opTimeout = 3 * time.Second
	// allocTimeout is agent-like: long enough that only real outages cancel a lock.
	allocTimeout = 30 * time.Second
	basePath  = "cilium/state/identities/v1"
)

var labelSets = func() []string {
	var s []string
	for i := 0; i < 12; i++ {
		s = append(s, fmt.Sprintf("k8s:app=svc%d;k8s:io.kubernetes.pod.namespace=ns%d", i, i%3))
	}
	return s
}()

// key is a label set, as Cilium's tests use for allocator keys.
type key string

func (k key) GetKey() string                       { return string(k) }
func (k key) GetAsMap() map[string]string          { return map[string]string{"labels": string(k)} }
func (k key) String() string                       { return string(k) }
func (k key) PutKey(v string) allocator.AllocatorKey { return key(v) }
func (k key) PutKeyFromMap(m map[string]string) allocator.AllocatorKey {
	return key(m["labels"])
}
func (k key) PutValue(any, any) allocator.AllocatorKey { return k }
func (k key) Value(any) any                            { return nil }

type agent struct {
	name  string
	alloc *allocator.Allocator
}

type holding struct {
	id   idpool.ID
	refs int
}

type machine struct {
	agents []*agent
	mu     sync.Mutex
	// held[agent][labels] is what the model knows the agent holds.
	held []map[string]*holding
}

func newAgent(i int) *agent {
	logger := slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelWarn})).With("agent", i)
	var client kvstore.BackendOperations
	for {
		c, errCh := kvstore.NewClient(context.Background(), logger, "etcd",
			map[string]string{kvstore.EtcdOptionConfig: "/etc/cilium/etcd-config.yaml"},
			kvstore.ExtraOptions{LeaseTTL: 30 * time.Second, NoEndpointStatusChecks: true})
		err := <-errCh
		if err == nil && c != nil {
			client = c
			break
		}
		log.Printf("agent%d: waiting for etcd: %v", i, err)
		if c != nil {
			c.Close()
		}
		time.Sleep(time.Second)
	}
	backend, err := kvstoreallocator.NewKVStoreBackend(logger, kvstoreallocator.KVStoreBackendConfiguration{
		BasePath: basePath, Suffix: fmt.Sprintf("agent%d", i), Typ: key(""), Backend: client,
	})
	if err != nil {
		log.Fatalf("backend: %v", err)
	}
	a, err := allocator.NewAllocator(logger, key(""), backend,
		allocator.WithMin(minID), allocator.WithMax(maxID),
		// As cilium-agent in kvstore mode: master key protection, and local key
		// sync (re-creates value keys after lease loss), at a shortened interval.
		allocator.WithMasterKeyProtection(), allocator.WithSyncInterval(30*time.Second))
	if err != nil {
		log.Fatalf("allocator: %v", err)
	}
	for {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		err := a.WaitForInitialSync(ctx)
		cancel()
		if err == nil {
			break
		}
		log.Printf("agent%d: waiting for initial sync: %v", i, err)
	}
	return &agent{name: fmt.Sprintf("agent%d", i), alloc: a}
}

func main() {
	m := &machine{}
	for i := 0; i < numAgents; i++ {
		m.agents = append(m.agents, newAgent(i))
		m.held = append(m.held, map[string]*holding{})
	}
	log.Printf("all agents synced")
	lifecycle.SetupComplete(map[string]any{"agents": numAgents})
	for {
		if _, err := os.Stat("/workload-active"); err == nil {
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if f, err := os.Create("/timeline-ready"); err == nil {
		f.Close()
	}
	assert.Reachable("the workload starts", nil)

	hegel.Workload(func(tc hegel.TestCase) {
		hegel.RunStateful(tc, m,
			hegel.WithConcurrency(),
			hegel.WithStatefulStepCount(math.MaxInt),
			hegel.WithPauseFaultsInvariants("InvariantQuiescent"),
		)
	}, hegel.WithPhases(hegel.PhaseGenerate), hegel.SuppressHealthCheck(hegel.TooSlow))
}

// checkAgainstOthers judges an identity agent ai just learned for labels
// against every other agent's live holdings. Caller holds m.mu.
func (m *machine) checkAgainstOthers(ai int, labels string, id idpool.ID, how string) {
	for oj, hs := range m.held {
		if oj == ai {
			continue
		}
		for l, h := range hs {
			if h.refs <= 0 {
				continue
			}
			if l == labels {
				assert.Always(h.id == id, "agents holding the same labels have the same identity", map[string]any{
					"labels": labels, "agent": ai, "id": uint64(id), "other_agent": oj, "other_id": uint64(h.id), "via": how})
			} else {
				assert.Always(h.id != id, "agents holding different labels never share an identity", map[string]any{
					"labels": labels, "agent": ai, "id": uint64(id), "other_agent": oj, "other_labels": l, "via": how})
				if h.id == id {
					log.Printf("COLLISION id=%d agent%d=%q agent%d=%q via=%s", id, ai, labels, oj, l, how)
				}
			}
		}
	}
}

func (m *machine) RuleAllocate(tc hegel.TestCase) {
	ai := hegel.Draw(tc, hegel.Integers(0, numAgents-1))
	labels := hegel.Draw(tc, hegel.SampledFrom(labelSets))
	ctx, cancel := context.WithTimeout(context.Background(), allocTimeout)
	defer cancel()
	id, isNew, firstUse, err := m.agents[ai].alloc.Allocate(ctx, key(labels))
	if err != nil {
		assert.Sometimes(true, "an allocation fails", map[string]any{"err": err.Error()})
		return
	}
	assert.Always(id >= minID && id <= maxID, "allocated identity is in the configured range", map[string]any{"id": uint64(id)})
	assert.Sometimes(isNew, "an allocation creates a new identity", nil)
	assert.Sometimes(!isNew && firstUse, "an agent reuses an identity another agent created", nil)
	m.mu.Lock()
	defer m.mu.Unlock()
	h := m.held[ai][labels]
	if h != nil && h.refs > 0 {
		assert.Always(h.id == id, "an agent's repeated allocation returns the identity it holds", map[string]any{
			"labels": labels, "agent": ai, "held": uint64(h.id), "got": uint64(id)})
	}
	m.checkAgainstOthers(ai, labels, id, "allocate")
	if h == nil || h.refs <= 0 {
		h = &holding{id: id}
		m.held[ai][labels] = h
	}
	h.refs++
}

func (m *machine) RuleRelease(tc hegel.TestCase) {
	ai := hegel.Draw(tc, hegel.Integers(0, numAgents-1))
	labels := hegel.Draw(tc, hegel.SampledFrom(labelSets))
	m.mu.Lock()
	h := m.held[ai][labels]
	if h == nil || h.refs <= 0 {
		m.mu.Unlock()
		return
	}
	// Drop it from the model before releasing: once released, nothing more is promised.
	h.refs--
	m.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), allocTimeout)
	defer cancel()
	_, err := m.agents[ai].alloc.Release(ctx, key(labels))
	if err != nil {
		assert.Sometimes(true, "a release fails", map[string]any{"err": err.Error()})
	}
}

// RuleLookup reads an identity back, from the kvstore or the agent's cache.
func (m *machine) RuleLookup(tc hegel.TestCase) {
	ai := hegel.Draw(tc, hegel.Integers(0, numAgents-1))
	labels := hegel.Draw(tc, hegel.SampledFrom(labelSets))
	noCache := hegel.Draw(tc, hegel.WeightedBooleans(0.5))
	ctx, cancel := context.WithTimeout(context.Background(), opTimeout)
	defer cancel()
	var id idpool.ID
	var err error
	if noCache {
		id, err = m.agents[ai].alloc.GetNoCache(ctx, key(labels))
	} else {
		id, err = m.agents[ai].alloc.Get(ctx, key(labels))
	}
	if err != nil || id == idpool.NoID {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	via := "get"
	if noCache {
		via = "get-nocache"
	}
	assert.Sometimes(true, "a lookup finds an identity", map[string]any{"via": via})
	m.checkAgainstOthers(-1, labels, id, via)
}

// RuleLookupByID resolves a held identity back to labels through another agent's cache.
func (m *machine) RuleLookupByID(tc hegel.TestCase) {
	ai := hegel.Draw(tc, hegel.Integers(0, numAgents-1))
	m.mu.Lock()
	type pair struct {
		labels string
		id     idpool.ID
	}
	var ps []pair
	for _, hs := range m.held {
		for l, h := range hs {
			if h.refs > 0 {
				ps = append(ps, pair{l, h.id})
			}
		}
	}
	m.mu.Unlock()
	if len(ps) == 0 {
		return
	}
	p := ps[hegel.Draw(tc, hegel.Integers(0, len(ps)-1))]
	ctx, cancel := context.WithTimeout(context.Background(), opTimeout)
	defer cancel()
	k, err := m.agents[ai].alloc.GetByID(ctx, p.id)
	if err != nil || k == nil {
		return
	}
	got := k.GetKey()
	m.mu.Lock()
	defer m.mu.Unlock()
	// Re-check the pair is still held; a concurrent release ends the promise.
	still := false
	for _, hs := range m.held {
		if h := hs[p.labels]; h != nil && h.refs > 0 && h.id == p.id {
			still = true
		}
	}
	if !still {
		return
	}
	assert.Sometimes(true, "an agent resolves a held identity by ID", nil)
	assert.Always(got == p.labels, "an identity held by an agent resolves to its labels on every agent", map[string]any{
		"id": uint64(p.id), "want": p.labels, "got": got, "agent": ai})
}

// InvariantQuiescent: once faults stop, every agent can allocate again and
// agrees with the others on every held identity.
func (m *machine) InvariantQuiescent(tc hegel.TestCase) {
	deadline := time.Now().Add(120 * time.Second)
	labels := labelSets[0]
	for ai, a := range m.agents {
		var err error
		for time.Now().Before(deadline) {
			ctx, cancel := context.WithTimeout(context.Background(), allocTimeout)
			var id idpool.ID
			id, _, _, err = a.alloc.Allocate(ctx, key(labels))
			cancel()
			if err == nil {
				m.mu.Lock()
				m.checkAgainstOthers(ai, labels, id, "quiescent")
				h := m.held[ai][labels]
				if h == nil || h.refs <= 0 {
					h = &holding{id: id}
					m.held[ai][labels] = h
				}
				h.refs++
				m.mu.Unlock()
				break
			}
			time.Sleep(500 * time.Millisecond)
		}
		assert.Always(err == nil, "every agent can allocate identities after faults stop", map[string]any{
			"agent": ai, "err": fmt.Sprint(err)})
	}
	_ = strings.TrimSpace
}
