# PostgreSQL with NetBox's schema already migrated: the official image's init
# scripts restore the dump on first boot, which takes seconds instead of the
# minutes that `manage.py migrate` takes.
FROM postgres:17-trixie
COPY postgres/netbox-schema.sql.gz /docker-entrypoint-initdb.d/10-netbox-schema.sql.gz
