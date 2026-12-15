E=--endpoints=http://etcd1:2379,http://etcd2:2379,http://etcd3:2379
etcdctl $E endpoint status -w table 2>&1
echo "== locks"; etcdctl $E get --prefix cilium/state/identities/v1/locks -w json 2>&1 | jq -c '.kvs[]? | {k:(.key|@base64d), lease, cr:.create_revision}'
echo "== leases"; etcdctl $E lease list 2>&1
echo "== value keys"; etcdctl $E get --prefix cilium/state/identities/v1/value --keys-only 2>&1 | grep . | head -30
echo "== id keys"; etcdctl $E get --prefix cilium/state/identities/v1/id 2>&1 | paste - - | head -30
echo "== other"; etcdctl $E get --prefix cilium --keys-only 2>&1 | grep -v identities | grep . | head
