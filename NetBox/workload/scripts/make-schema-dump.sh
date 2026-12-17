#!/bin/sh
# Regenerate postgres/netbox-schema.sql.gz: migrate a scratch database with the
# NetBox image, create the admin user, and dump it.
set -eu
cd "$(dirname "$0")/.."
net=netbox-schema-$$
docker network create "$net" >/dev/null
trap 'docker rm -f nbschema-pg nbschema-mig >/dev/null 2>&1; docker network rm "$net" >/dev/null 2>&1' EXIT
docker run -d --name nbschema-pg --network "$net" --network-alias postgres \
  -e POSTGRES_DB=netbox -e POSTGRES_USER=netbox -e POSTGRES_PASSWORD=netbox postgres:17-trixie >/dev/null
docker run --name nbschema-mig --network "$net" -e DB_HOST=postgres -e REDIS_HOST=none \
  netbox-antithesis:latest migrate
docker exec nbschema-pg pg_dump -U netbox --no-owner netbox | gzip -9 > postgres/netbox-schema.sql.gz
ls -l postgres/netbox-schema.sql.gz
