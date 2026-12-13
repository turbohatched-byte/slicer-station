"""Start-on-click helper for Slicer Station.

The home page calls this to start a slicer that is stopped, then waits until
it answers before opening it. Uses only the Python standard library.

  GET  /api/slicer/status?app=elegoo   {"state": "stopped" | "starting" | "ready"}
  POST /api/slicer/start?app=elegoo    starts the container if it is stopped

It talks to Docker through /var/run/docker.sock, but only ever touches the
containers listed in APPS below. Nothing else on the server can be changed
through it.
"""

import http.client
import json
import socket
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# app name used by the home page -> (container name, port inside the network)
APPS = {
    "elegoo": ("elegooslicer", 3001),
    "orca": ("orcaslicer", 3001),
}
DOCKER_SOCK = "/var/run/docker.sock"


class DockerConnection(http.client.HTTPConnection):
    """HTTP over the Docker unix socket."""

    def __init__(self):
        super().__init__("docker", timeout=30)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(DOCKER_SOCK)


def docker(method, path):
    conn = DockerConnection()
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, (json.loads(body) if body else None)
    finally:
        conn.close()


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
            self.send_json(200, {"state": state_of(container, port)})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def log_message(self, fmt, *args):
        pass  # the page polls every second; keep the log quiet


if __name__ == "__main__":
    print("Slicer launcher on port 8001", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
