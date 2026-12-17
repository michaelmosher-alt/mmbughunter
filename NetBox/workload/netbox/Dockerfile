# NetBox, built from the upstream release tag, with the Antithesis Python SDK
# for coverage instrumentation.
FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl jq procps postgresql-client redis-tools build-essential libpq-dev \
      libxml2-dev libxslt1-dev libffi-dev libssl-dev zlib1g-dev libjpeg-dev \
    && rm -rf /var/lib/apt/lists/*
ARG NETBOX_REF=v4.7.7
RUN git clone --depth 1 --branch ${NETBOX_REF} https://github.com/netbox-community/netbox.git /opt/netbox \
    && rm -rf /opt/netbox/.git
RUN pip install --no-cache-dir -r /opt/netbox/requirements.txt antithesis==0.4.1 coverage
COPY netbox/configuration.py /opt/netbox/netbox/netbox/configuration.py
COPY netbox/entrypoint.sh /usr/local/bin/netbox-entrypoint
RUN chmod 755 /usr/local/bin/netbox-entrypoint \
    && mkdir -p /opt/antithesis/catalog && ln -s /opt/netbox/netbox /opt/antithesis/catalog/netbox \
    && cd /opt/netbox/netbox && python -m compileall -q . >/dev/null
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["/usr/local/bin/netbox-entrypoint"]
CMD ["web"]
