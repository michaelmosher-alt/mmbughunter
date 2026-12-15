FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends curl jq ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=etcd /usr/local/bin/etcdctl /usr/local/bin/etcdctl
COPY out/driver /usr/local/bin/driver
COPY out/symbols /symbols
COPY driver/etcd-config.yaml /etc/cilium/etcd-config.yaml
COPY driver/first_start_workload driver/serial_driver_wait /opt/antithesis/test/v1/main/
RUN chmod 755 /opt/antithesis/test/v1/main/*
CMD ["/usr/local/bin/driver"]
