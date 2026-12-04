#!/usr/bin/env python3
"""about:top: a tiny local resource monitor. Serves a dashboard on 127.0.0.1 only."""
import getpass
import json
import os
import platform
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

HOST = "127.0.0.1"
PORT = int(os.environ.get("ABOUT_TOP_PORT", "8765"))
INTERVAL = 1.5          # seconds between samples
HISTORY = 120           # samples kept for sparklines (~3 min)
ROOT = Path(__file__).resolve().parent
INSTANCE = secrets.token_hex(16)
TOKEN = secrets.token_urlsafe(24)   # required for kill requests
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
MACOS = platform.system() == "Darwin"
DATA_VOLUME = "/System/Volumes/Data" if os.path.exists("/System/Volumes/Data") else "/"

lock = threading.Lock()
snapshot = {}
history = {k: deque(maxlen=HISTORY) for k in ("cpu", "mem", "rx", "tx", "dr", "dw")}


def sysctl(name):
    try:
        return subprocess.check_output(["sysctl", "-n", name], text=True, timeout=2, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return None


def vm_stat():
    """Pages occupied by compressor etc. (psutil doesn't expose compressed memory on macOS)."""
    try:
        out = subprocess.check_output(["vm_stat"], text=True, timeout=2, stderr=subprocess.DEVNULL)
    except Exception:
        return {}
    match = re.search(r"page size of (\d+)", out)
    if not match:
        return {}
    page = int(match.group(1))
    vals = {}
    for line in out.splitlines()[1:]:
        k, _, v = line.partition(":")
        v = v.strip().rstrip(".")
        if v.isdigit():
            vals[k.strip().strip('"')] = int(v) * page
    return vals


def net_counters():
    """Sum physical/VPN interfaces only; loopback (lo0) would count this dashboard's own traffic."""
    tot = [0, 0]
    ignored = ("lo", "gif", "stf", "anpi", "ap", "awdl", "llw", "bridge") if MACOS else ("lo",)
    for nic, c in psutil.net_io_counters(pernic=True).items():
        if nic.startswith(ignored):
            continue
        tot[0] += c.bytes_recv
        tot[1] += c.bytes_sent
    return tot


def optional_metric(read):
    try:
        return read()
    except (OSError, psutil.AccessDenied, NotImplementedError):
        return None


def process_rows():
    rows = []
    for p in psutil.process_iter(["pid", "name", "username", "cpu_percent", "memory_info", "num_threads"], ad_value=None):
        i = p.info
        mi = i["memory_info"]
        rows.append([i["pid"], i["name"] or "?", i["username"] or "", round(i["cpu_percent"] or 0, 1),
                      mi.rss if mi else 0, i["num_threads"] or 0])
    return rows


def sample_forever():
    last_net = net_counters()
    last_disk = optional_metric(psutil.disk_io_counters)
    last_t = time.monotonic()
    psutil.cpu_percent(percpu=True)
    cpu_model = platform.machine()
    boot_time = optional_metric(psutil.boot_time)
    host = socket.gethostname()
    if MACOS:
        cpu_model = sysctl("machdep.cpu.brand_string") or cpu_model
        try:
            host = subprocess.check_output(["scutil", "--get", "ComputerName"], text=True, timeout=2, stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.SubprocessError):
            pass
    while True:
        time.sleep(INTERVAL)
        now = time.monotonic()
        dt = max(now - last_t, 1e-6)
        last_t = now

        cores = psutil.cpu_percent(percpu=True)
        total = sum(cores) / len(cores)

        vm = psutil.virtual_memory()
        sw = optional_metric(psutil.swap_memory)
        vs = vm_stat() if MACOS else {}
        level = sysctl("kern.memorystatus_level") if MACOS else None  # % of memory "free" per the kernel
        pressure = 100 - int(level) if level and level.isdigit() else None

        du = psutil.disk_usage(DATA_VOLUME)
        dio = optional_metric(psutil.disk_io_counters)
        net = net_counters()
        rx = (net[0] - last_net[0]) / dt
        tx = (net[1] - last_net[1]) / dt
        dr = (dio.read_bytes - last_disk.read_bytes) / dt if dio and last_disk else 0
        dw = (dio.write_bytes - last_disk.write_bytes) / dt if dio and last_disk else 0
        last_net, last_disk = net, dio

        bat = optional_metric(psutil.sensors_battery)

        procs = optional_metric(process_rows)

        snap = {
            "ts": time.time(),
            "host": host,
            "user": getpass.getuser(),
            "uptime": time.time() - boot_time if boot_time is not None else None,
            "cpu": {"model": cpu_model, "total": round(total, 1), "cores": cores,
                    "load": os.getloadavg(), "count": len(cores)},
            "mem": {"total": vm.total, "used": vm.used, "available": vm.available, "percent": vm.percent,
                    "wired": getattr(vm, "wired", None), "active": getattr(vm, "active", 0),
                    "inactive": getattr(vm, "inactive", 0), "free": vm.free,
                    "compressed": vs.get("Pages occupied by compressor"), "pressure": pressure},
            "swap": {"total": sw.total, "used": sw.used, "percent": sw.percent} if sw else None,
            "disk": {"total": du.total, "used": du.used, "free": du.free, "percent": du.percent,
                     "read": dr, "write": dw},
            "net": {"rx": rx, "tx": tx, "rx_total": net[0], "tx_total": net[1]},
            "battery": None if bat is None else {"percent": bat.percent, "plugged": bat.power_plugged,
                                                 "secsleft": bat.secsleft if bat.secsleft >= 0 else None},
            "procs": procs,
        }
        with lock:
            snapshot.clear()
            snapshot.update(snap)
            for k, v in (("cpu", total), ("mem", vm.percent), ("rx", rx), ("tx", tx), ("dr", dr), ("dw", dw)):
                history[k].append(round(v, 1))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        # Blocks DNS-rebinding: only answer requests addressed to localhost.
        return self.headers.get("Host") in ALLOWED_HOSTS

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        if self.path == "/health":
            return self._send(200, f"about-top {os.getpid()} {INSTANCE}".encode(), "text/plain")
        if self.path in ("/", "/index.html"):
            html = (ROOT / "index.html").read_text(encoding="utf-8").replace("__ABOUT_TOP_TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if self.path == "/api/stats":
            with lock:
                body = dict(snapshot, history={k: list(v) for k, v in history.items()})
            return self._send(200, body)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-About-Top-Token") != TOKEN:
            return self._send(403, {"error": "forbidden"})
        if self.path != "/api/kill":
            return self._send(404, {"error": "not found"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            pid = int(req["pid"])
        except Exception:
            return self._send(400, {"error": "bad request"})
        if pid <= 1 or pid == os.getpid():
            return self._send(400, {"error": "refusing to kill that process"})
        try:
            os.kill(pid, signal.SIGKILL if req.get("force") else signal.SIGTERM)
            return self._send(200, {"ok": True})
        except ProcessLookupError:
            return self._send(404, {"error": "process no longer exists"})
        except PermissionError:
            return self._send(403, {"error": "permission denied (owned by another user)"})


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=sample_forever, daemon=True).start()
    pidfile = ROOT / f".about-top-{PORT}.pid"
    pidfile.write_text(f"{os.getpid()} {INSTANCE}\n", encoding="ascii")
    print(f"about:top running at http://localhost:{PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
