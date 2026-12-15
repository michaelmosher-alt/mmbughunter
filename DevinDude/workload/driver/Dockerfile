# Driver image: the hegel driver, the fake adb, and nix-android's controller
# scripts (the system under test) at the pinned commit, run unmodified.
FROM python:3.15-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends bash jq gawk coreutils sed grep procps curl \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir hegeltest==0.5.8 antithesis==0.4.1
# System under test: nix-android's engine and phase scripts.
COPY engine /sut/engine
COPY scripts/bootstrap.sh scripts/assist-play.sh /sut/scripts/
COPY antithesis/nixdroid/driver/fakeadb.py /usr/local/bin/adb
COPY antithesis/nixdroid/driver/driver.py antithesis/nixdroid/driver/catalog.py antithesis/nixdroid/driver/oracle.py /driver/
RUN chmod 755 /usr/local/bin/adb && mkdir -p /opt/antithesis /work && ln -s /driver /opt/antithesis/catalog
COPY antithesis/nixdroid/driver/first_start_workload antithesis/nixdroid/driver/serial_driver_wait /opt/antithesis/test/v1/main/
RUN chmod 755 /opt/antithesis/test/v1/main/*
ENV PYTHONUNBUFFERED=1 NIX_ANDROID_SRC=/sut NIX_ANDROID_BASH=/bin/bash WORK=/work APK_DIR=/work/apks
WORKDIR /driver
CMD ["python", "-m", "antithesis", "/driver/driver.py"]
