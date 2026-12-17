FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends curl jq procps \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir hegeltest==0.5.9 antithesis==0.4.1 requests
COPY driver/netbox_workload.py /driver/netbox_workload.py
RUN mkdir -p /opt/antithesis/catalog && ln -s /driver /opt/antithesis/catalog/driver
COPY driver/first_start_workload driver/serial_driver_wait /opt/antithesis/test/v1/main/
RUN chmod 755 /opt/antithesis/test/v1/main/*
ENV PYTHONUNBUFFERED=1
CMD ["python", "/driver/netbox_workload.py"]
