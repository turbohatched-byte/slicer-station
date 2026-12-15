"""Start-on-click helper for Slicer Station.

The home page calls this to start a slicer that is stopped, then waits until
it answers before opening it. Uses only the Python standard library.

  GET  /api/slicer/status?app=elegoo   {"state": "stopped" | "starting" | "ready"}
  POST /api/slicer/start?app=elegoo    starts the container if it is stopped

It also stops a slicer once no browser has been connected to it for
IDLE_MINUTES (default 10). It checks once a minute by counting open
connections to the slicer's web port inside the container.

If PRINTER_IPS is set, it also stops Elegoo Slicer SEND_STOP_MINUTES
(default 2) after the slicer last uploaded a file to one of the printers.

It talks to Docker through /var/run/docker.sock, but only ever touches the
containers listed in APPS below. Nothing else on the server can be changed
through it.
"""

import http.client
import json
import os
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# app name used by the home page -> (container name, port inside the network)
APPS = {
    "elegoo": ("elegooslicer", 3001),
    "orca": ("orcaslicer", 3001),
}
DOCKER_SOCK = "/var/run/docker.sock"
IDLE_MINUTES = float(os.environ.get("IDLE_MINUTES", "10"))

# Stop Elegoo Slicer this many minutes after it sends a print to the printer.
# A send shows up as a connection to the printer's port 80 (file upload);
# its normal status link uses port 1883 and the camera 8080, so they don't count.
# PRINTER_IPS is a comma-separated list (the CC2 and the CC1 both upload on port 80).
PRINTER_IPS = [ip.strip() for ip in
               os.environ.get("PRINTER_IPS", os.environ.get("PRINTER_IP", "")).split(",")
               if ip.strip()]
SEND_STOP_MINUTES = float(os.environ.get("SEND_STOP_MINUTES", "2"))
SEND_APP = "elegoo"
CHECK_EVERY = 60  # seconds


class DockerConnection(http.client.HTTPConnection):
    """HTTP over the Docker unix socket."""

    def __init__(self):
        super().__init__("docker", timeout=30)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(DOCKER_SOCK)


def docker(method, path, payload=None, raw=False):
    conn = DockerConnection()
    try:
        headers, body = {}, None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        if raw:
            return resp.status, data
        return resp.status, (json.loads(data) if data else None)
    finally:
        conn.close()


def tcp_table(container):
    """The container's TCP connections as (local, remote, state) hex strings."""
    status, data = docker("POST", f"/containers/{container}/exec", {
        "AttachStdout": True, "AttachStderr": False, "Tty": True,
        "Cmd": ["cat", "/proc/net/tcp", "/proc/net/tcp6"],
    })
    if status != 201:
        raise RuntimeError(f"Docker exec said {status}")
    status, out = docker("POST", f"/exec/{data['Id']}/start",
                         {"Detach": False, "Tty": True}, raw=True)
    if status != 200:
        raise RuntimeError(f"Docker exec start said {status}")
    rows = []
    for line in out.decode(errors="replace").splitlines():
        parts = line.split()
        # columns: sl local_address rem_address st ...
        if len(parts) > 3 and ":" in parts[1] and parts[0] != "sl":
            rows.append((parts[1], parts[2], parts[3]))
    return rows


def browser_connections(container, port):
    """How many open (ESTABLISHED) connections the slicer's web port has."""
    want = f":{port:04X}"
    return sum(1 for local, _, st in tcp_table(container)
               if local.endswith(want) and st == "01")


def is_running(container):
    status, data = docker("GET", f"/containers/{container}/json")
    if status != 200:
        raise RuntimeError(f"Docker says {status} for {container}")
    return bool(data["State"]["Running"])


def answers(container, port):
    """True once the slicer's web page responds (any HTTP answer counts)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the slicers use a self-signed certificate
    conn = http.client.HTTPSConnection(container, port, timeout=3, context=ctx)
    try:
        conn.request("GET", "/")
        conn.getresponse().read(0)
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def state_of(container, port):
    if not is_running(container):
        return "stopped"
    return "ready" if answers(container, port) else "starting"


# container -> last time someone was connected (or it was started)
last_used = {}
last_used_lock = threading.Lock()


def mark_used(container):
    with last_used_lock:
        last_used[container] = time.time()


def idle_watch():
    """Stop slicers that nobody has had open for IDLE_MINUTES."""
    while True:
        time.sleep(CHECK_EVERY)
        for container, port in APPS.values():
            try:
                if not is_running(container):
                    with last_used_lock:
                        last_used.pop(container, None)
                    continue
                with last_used_lock:
                    last_used.setdefault(container, time.time())
                if browser_connections(container, port) > 0:
                    mark_used(container)
                    continue
                with last_used_lock:
                    idle_for = time.time() - last_used[container]
                if idle_for >= IDLE_MINUTES * 60:
                    print(f"Stopping {container}: idle for {idle_for / 60:.0f} min", flush=True)
                    docker("POST", f"/containers/{container}/stop?t=20")
                    with last_used_lock:
                        last_used.pop(container, None)
            except Exception as e:
                print(f"Idle check for {container} failed: {e}", flush=True)


def printer_hex(ip, port):
    """10.0.0.225:80 -> 'E100000A:0050', the way /proc/net/tcp writes it."""
    return socket.inet_aton(ip)[::-1].hex().upper() + f":{port:04X}"


def send_watch():
    """Stop Elegoo Slicer a little while after it uploads a print."""
    container = APPS[SEND_APP][0]
    uploads = {printer_hex(ip, 80): ip for ip in PRINTER_IPS}
    last_upload = None
    while True:
        time.sleep(5)
        try:
            if not is_running(container):
                last_upload = None
                continue
            sending = [uploads[r] for _, r, _ in tcp_table(container) if r in uploads]
            if sending:
                if last_upload is None:
                    print(f"{container} is sending a print to {sending[0]}", flush=True)
                last_upload = time.time()
            elif last_upload and time.time() - last_upload >= SEND_STOP_MINUTES * 60:
                print(f"Stopping {container}: print sent", flush=True)
                docker("POST", f"/containers/{container}/stop?t=20")
                last_upload = None
                with last_used_lock:
                    last_used.pop(container, None)
        except Exception as e:
            print(f"Send check for {container} failed: {e}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "SlicerLauncher/1.0"

    def send_json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def app(self):
        name = parse_qs(urlparse(self.path).query).get("app", [""])[0]
        return APPS.get(name)

    def do_GET(self):
        if urlparse(self.path).path != "/api/slicer/status":
            return self.send_json(404, {"error": "Not found"})
        app = self.app()
        if not app:
            return self.send_json(404, {"error": "Unknown slicer"})
        try:
            self.send_json(200, {"state": state_of(*app)})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def do_POST(self):
        if urlparse(self.path).path != "/api/slicer/start":
            return self.send_json(404, {"error": "Not found"})
        app = self.app()
        if not app:
            return self.send_json(404, {"error": "Unknown slicer"})
        container, port = app
        try:
            if not is_running(container):
                status, data = docker("POST", f"/containers/{container}/start")
                if status not in (204, 304):
                    msg = (data or {}).get("message", f"Docker said {status}")
                    return self.send_json(500, {"error": msg})
                print(f"Started {container}", flush=True)
            mark_used(container)
            self.send_json(200, {"state": state_of(container, port)})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass  # the page polls every second; keep the log quiet


if __name__ == "__main__":
    print(f"Slicer launcher on port 8001 (stops slicers after {IDLE_MINUTES:g} idle min)", flush=True)
    threading.Thread(target=idle_watch, daemon=True).start()
    if PRINTER_IPS:
        print(f"Will stop Elegoo Slicer {SEND_STOP_MINUTES:g} min after it sends a print to "
              f"{', '.join(PRINTER_IPS)}", flush=True)
        threading.Thread(target=send_watch, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
