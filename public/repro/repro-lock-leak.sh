#!/bin/sh
# Deterministic repro of finding 1 from Antithesis run 271375dcbc610dee54b256cc89cc297e-69-2.
# Replays the failing moment (faults have stopped, etcd healthy, leader at term 11)
# and lists the identity lock keys still held under a live session lease.
# Runs on the live run, or on an ended run with --source-run-id through a debugging session.
R=${1:-271375dcbc610dee54b256cc89cc297e-69-2}
snouty runs exec "$R" 6310374851325116980 173.88228439493105 --container driver --timeout 1m \
  "$(cat "$(dirname "$0")/inspect-etcd.sh")"
