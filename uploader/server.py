"""Tiny upload service for Slicer Station.

Saves 3D model files into the shared prints folder so both slicers can open them.
Uses only the Python standard library.

  GET  /api/files              list files
  POST /api/upload?name=X      body = raw file bytes
  POST /api/delete?name=X      delete a file

Every request needs the same login as the slicers (HTTP Basic auth).
"""

import base64
import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PRINTS_DIR = os.environ.get("PRINTS_DIR", "/prints")
USER = os.environ.get("SLICER_USER", "")
PASSWORD = os.environ.get("SLICER_PASSWORD", "")
MAX_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
ALLOWED = {".3mf", ".stl", ".step", ".stp", ".obj", ".amf", ".gcode"}
EXPECTED = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
CHUNK = 1024 * 1024


def clean_name(raw):
    """Return a safe file name, or None if it isn't an allowed model file."""
    name = os.path.basename((raw or "").replace("\\", "/")).strip()
    name = re.sub(r"[^\w.\- ]+", "_", name)
    root, ext = os.path.splitext(name)
    root = root.strip(" .")
    if not root or ext.lower() not in ALLOWED:
        return None
    return root[:120] + ext.lower()


def unique_path(name):
    root, ext = os.path.splitext(name)
    path = os.path.join(PRINTS_DIR, name)
    n = 2
    while os.path.exists(path):
        path = os.path.join(PRINTS_DIR, f"{root} ({n}){ext}")
        n += 1
    return path


class Handler(BaseHTTPRequestHandler):
    server_version = "SlicerUploader/1.0"

    # ---- helpers -------------------------------------------------------
    def send_json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        got = self.headers.get("Authorization", "")
        if USER and PASSWORD and hmac.compare_digest(got.encode(), EXPECTED.encode()):
            return True
        # No WWW-Authenticate header: the page shows its own login form.
        self.send_json(401, {"error": "Wrong user name or password"})
        return False

    def query_name(self):
        qs = parse_qs(urlparse(self.path).query)
        return qs.get("name", [""])[0]

    # ---- routes --------------------------------------------------------
    def do_GET(self):
        if urlparse(self.path).path != "/api/files":
            return self.send_json(404, {"error": "Not found"})
        if not self.authorized():
            return
        files = []
        for entry in os.scandir(PRINTS_DIR):
            if entry.is_file() and os.path.splitext(entry.name)[1].lower() in ALLOWED:
                st = entry.stat()
                files.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime})
        files.sort(key=lambda f: f["mtime"], reverse=True)
        self.send_json(200, {"files": files})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/upload":
            return self.upload()
        if path == "/api/delete":
            return self.delete()
        self.send_json(404, {"error": "Not found"})

    def upload(self):
        if not self.authorized():
            return
        name = clean_name(self.query_name())
        if not name:
            return self.send_json(400, {"error": "Only 3MF, STL, STEP, OBJ, AMF or G-code files"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.send_json(411, {"error": "Missing file size"})
        if length <= 0 or length > MAX_BYTES:
            return self.send_json(413, {"error": f"File must be under {MAX_BYTES // 1048576} MB"})

        final = unique_path(name)
        tmp = os.path.join(PRINTS_DIR, f".upload-{os.getpid()}-{id(self)}.part")
        remaining = length
        try:
            with open(tmp, "wb") as out:
                while remaining > 0:
                    chunk = self.rfile.read(min(CHUNK, remaining))
                    if not chunk:
                        raise ConnectionError("upload cut off")
                    out.write(chunk)
                    remaining -= len(chunk)
            os.replace(tmp, final)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            return self.send_json(500, {"error": "Upload failed, please try again"})
        self.send_json(200, {"saved": os.path.basename(final)})

    def delete(self):
        if not self.authorized():
            return
        raw = os.path.basename(self.query_name())
        path = os.path.join(PRINTS_DIR, raw)
        if not raw or raw.startswith(".") or not os.path.isfile(path):
            return self.send_json(404, {"error": "File not found"})
        os.remove(path)
        self.send_json(200, {"deleted": raw})

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)


if __name__ == "__main__":
    if not (USER and PASSWORD):
        raise SystemExit("Set SLICER_USER and SLICER_PASSWORD in .env")
    os.makedirs(PRINTS_DIR, exist_ok=True)
    print(f"Uploader saving to {PRINTS_DIR} on port 8000", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
