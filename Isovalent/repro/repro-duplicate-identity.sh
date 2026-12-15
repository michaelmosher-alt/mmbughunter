#!/bin/sh
# Finding 2 repro: run 6ec90fb614f6dfdb1107f6af5bf41265-69-2 (local key sync on, 30s timeouts).
# At this moment etcd holds two live identities, 273 and 278, for the same labels app=svc1.
R=${1:-6ec90fb614f6dfdb1107f6af5bf41265-69-2}
snouty runs exec "$R" 5839465194551504181 126.77325457218103 --container driver --timeout 1m '
E=--endpoints=http://etcd1:2379,http://etcd2:2379,http://etcd3:2379
etcdctl $E get --prefix "cilium/state/identities/v1/value/k8s:app=svc1;" -w json | jq -c ".kvs[]? | {k:(.key|@base64d), v:(.value|@base64d), cr:.create_revision}"
for i in 273 278; do etcdctl $E get cilium/state/identities/v1/id/$i -w json | jq -c ".kvs[]? | {id:$i, v:(.value|@base64d), cr:.create_revision}"; done'
