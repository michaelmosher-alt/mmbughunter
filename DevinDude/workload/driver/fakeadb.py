#!/usr/local/bin/python3 -IS
"""adb stand-in: forwards one adb command to the simulated device over HTTP.

The converge engine runs it as `$NIX_ANDROID_ADB -s SERIAL ARGS...`. Like adb,
it prints the device's stdout and stderr and exits with the remote command's
status; a transport failure (network fault, device rebooting) prints adb's
error and exits 1, and the command may or may not have run on the device.

NA_INV names the engine invocation, so the device log attributes each
command to it. NA_FAULTS, when set, is a file that gets one line per
transport failure, so the driver knows faults touched the invocation.
"""

import http.client
import json
import os
import sys

HOST = os.environ.get("DEVICE_HOST", "device")
PORT = int(os.environ.get("DEVICE_PORT", "5037"))
TIMEOUT = float(os.environ.get("FAKEADB_TIMEOUT", "5"))


def transport_error(serial: str, why: str) -> None:
    sys.stderr.write(f"adb: error: device '{serial}' not found\n")
    path = os.environ.get("NA_FAULTS")
    if path:
        with open(path, "a") as f:
            f.write(why.replace("\n", " ") + "\n")
    sys.exit(1)


def main() -> None:
    args = sys.argv[1:]
    serial = None
    if len(args) >= 2 and args[0] == "-s":
        serial, args = args[1], args[2:]
    if args[:1] == ["devices"]:
        sys.stdout.write("List of devices attached\n")
        sys.stdout.write(f"{os.environ.get('DEVICE_SERIAL', 'emulator-5554')}\tdevice\n")
        return
    if serial is None:
        sys.stderr.write("adb: more than one device/emulator\n")
        sys.exit(1)
    req = {"serial": serial, "argv": args, "inv": os.environ.get("NA_INV", "")}
    if args[:1] == ["install"]:
        path = args[-1]
        try:
            with open(path) as f:
                req["apk"] = json.load(f)
        except (OSError, ValueError) as e:
            sys.stderr.write(f"adb: failed to stat {path}: {e}\n")
            sys.exit(1)
    body = json.dumps(req)
    try:
        conn = http.client.HTTPConnection(HOST, PORT, timeout=TIMEOUT)
        conn.request("POST", "/adb", body, {"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            transport_error(serial, f"http {resp.status}")
        out = json.loads(data)
    except (OSError, http.client.HTTPException, ValueError) as e:
        transport_error(serial, repr(e))
    sys.stdout.write(out["stdout"])
    sys.stdout.flush()
    sys.stderr.write(out["stderr"])
    sys.exit(out["rc"])


if __name__ == "__main__":
    main()
