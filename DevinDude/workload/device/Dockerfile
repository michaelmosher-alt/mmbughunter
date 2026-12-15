# The simulated phone: answers adb commands the way an AOSP/Pixel device does.
FROM python:3.15-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends curl jq procps && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir antithesis==0.4.1
COPY antithesis/nixdroid/device/devicesim.py /device/
RUN mkdir -p /opt/antithesis /data && ln -s /device /opt/antithesis/catalog
ENV PYTHONUNBUFFERED=1 DEVICE_DATA=/data
WORKDIR /device
CMD ["python", "-m", "antithesis", "/device/devicesim.py"]
