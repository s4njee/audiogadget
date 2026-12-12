"""Serve the AudioGadget ring alert from the XDIS dashboard."""

import argparse
import json
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


FLEET = {"local": "Freya", "apollo": "Apollo", "windows": "Windows"}
STALE_SECONDS = 20  # The live monitor also expires host telemetry after 20 s.
MONITOR_READER = """
import json, time
from pathlib import Path

folder = Path.home() / '.cache/xdis-war-monitor'

def read(name):
    try:
        return json.loads((folder / name).read_text())
    except (OSError, ValueError):
        return {}

while True:
    print(json.dumps([read('telemetry.json'), read('single-encodes.json')]), flush=True)
    time.sleep(2)
"""


def fresh(data, now):
    return -5 <= now - data.get("when", 0) < STALE_SECONDS


def encoding_hosts(job):
    for host, worker in job.get("workers", {}).items():
        # The active count also includes jobs starting up or returning their output.
        current = worker.get("active", 0) > 0 and worker.get("fps", 0) > 0
        ahead = worker.get("lookahead_active", 0) > 0 and worker.get("lookahead_fps", 0) > 0
        if current or ahead:
            yield host


def alert_reasons(telemetry, progress, now):
    if not fresh(telemetry, now):
        return ("XDIS telemetry unavailable",)

    encoding = set()
    if fresh(progress, now):
        job = progress.get("vietnam", {})
        encoding.update(encoding_hosts(job))
        encoding.update(encoding_hosts(job.get("parallel_encode") or {}))

    reasons = []
    for key, name in FLEET.items():
        host = telemetry.get("hosts", {}).get(key, {})
        if host.get("online") is not True:
            reasons.append(f"{name} disconnected")
            continue
        # Older whole-file encodes are reported directly by host telemetry.
        video = host.get("active_video") or {}
        direct = video.get("phase") != "Verifying / publishing" and video.get("fps", 0) > 0
        if name not in encoding and not direct:
            reasons.append(f"{name} idle")
    return tuple(reasons)


class Monitor:
    def __init__(self, via, host):
        ssh = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
               "-oConnectTimeout=5", "-oServerAliveInterval=5", "-oServerAliveCountMax=2"]
        remote = shlex.join(["python3", "-u", "-c", MONITOR_READER])
        self.command = [*ssh, "--", via, shlex.join([*ssh, "--", host, remote])]
        self.latest = (0, ("XDIS monitor unavailable",))

    def watch(self):
        while True:
            try:
                with subprocess.Popen(self.command, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, text=True) as process:
                    for line in process.stdout:
                        try:
                            telemetry, progress = json.loads(line)
                            reasons = alert_reasons(telemetry, progress, time.time())
                        except (ValueError, TypeError, AttributeError):
                            reasons = ("XDIS monitor data invalid",)
                        self.update(reasons)
            except OSError as exc:
                print(f"XDIS monitor SSH: {exc}", flush=True)
            self.update(("XDIS monitor disconnected",))
            time.sleep(3)

    def update(self, reasons):
        if reasons != self.latest[1]:
            print(", ".join(reasons) or "All XDIS machines encoding", flush=True)
        self.latest = (time.monotonic(), reasons)

    def alert(self):
        received, reasons = self.latest
        return bool(reasons) or time.monotonic() - received >= STALE_SECONDS


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/xdis-alert":
            self.send_error(404)
            return
        # A separate endpoint leaves the voice and PCM server independent.
        self.send_response(503 if self.server.monitor.alert() else 204)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


class AlertServer(ThreadingHTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--via", required=True, help="SSH host that can reach the dashboard")
    parser.add_argument("--monitor", required=True, help="SSH alias for the dashboard host")
    args = parser.parse_args()
    monitor = Monitor(args.via, args.monitor)
    with AlertServer(("0.0.0.0", 8655), Handler) as server:
        server.monitor = monitor
        threading.Thread(target=monitor.watch, name="xdis-monitor", daemon=True).start()
        server.serve_forever()


if __name__ == "__main__":
    main()
