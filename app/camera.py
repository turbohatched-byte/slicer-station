"""Share the printer's camera: one connection to the printer, any number of viewers.

The Centauri Carbon 2 serves an MJPEG stream on port 8080 (path
"/?action=stream"; some reports say "/mjpeg", so both are tried). It only
allows a few viewers and its camera service is known to hang when pushed, so
this module keeps a single connection open while someone is watching, hands
every viewer the newest frame, and closes the connection IDLE seconds after the
last viewer leaves. Standard library only.
"""

import http.client
import threading
import time

PORT = 8080
PATHS = ["/?action=stream", "/mjpeg"]
IDLE = 20                 # seconds to keep the printer connection after the last viewer
MAX_FRAME = 2 * 1024 * 1024


class CameraError(Exception):
    pass


class Camera:
    def __init__(self):
        self.cond = threading.Condition()
        self.host = None
        self.frame = None          # newest JPEG bytes
        self.frame_no = 0
        self.frame_at = 0.0
        self.viewers = 0
        self.last_viewer = 0.0
        self.thread = None
        self.error = None
        self.path = None           # the path that worked

    # ---- viewers -------------------------------------------------------------

    def _ensure(self, host):
        with self.cond:
            if host != self.host:
                self.host, self.frame, self.path, self.error = host, None, None, None
            self.last_viewer = time.time()
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, args=(host,), daemon=True)
                self.thread.start()

    def snapshot(self, host, timeout=8):
        """The newest frame (waits for one if needed)."""
        self._ensure(host)
        deadline = time.time() + timeout
        with self.cond:
            while self.frame is None or time.time() - self.frame_at > 5:
                left = deadline - time.time()
                if left <= 0:
                    raise CameraError(self.error or "The camera did not send a picture")
                self.cond.wait(min(left, 1))
            self.last_viewer = time.time()
            return self.frame

    def frames(self, host, max_fps=8):
        """Yield frames for one viewer until it goes away (the caller stops iterating)."""
        self._ensure(host)
        with self.cond:
            self.viewers += 1
        try:
            seen = -1
            gap = 1.0 / max_fps
            while True:
                with self.cond:
                    self.last_viewer = time.time()
                    if self.frame_no == seen or self.frame is None:
                        self.cond.wait(10)
                    if self.frame is None or self.frame_no == seen:
                        if self.thread is None or not self.thread.is_alive():
                            raise CameraError(self.error or "The camera stopped")
                        continue
                    seen, frame = self.frame_no, self.frame
                yield frame
                time.sleep(gap)
        finally:
            with self.cond:
                self.viewers -= 1
                self.last_viewer = time.time()

    # ---- the one printer connection -----------------------------------------

    def _idle(self, host):
        with self.cond:
            return host != self.host or (self.viewers == 0 and time.time() - self.last_viewer > IDLE)

    def _run(self, host):
        wait = 2
        while not self._idle(host):
            try:
                self._stream(host)
                wait = 2
            except Exception as exc:                 # keep trying while someone watches
                with self.cond:
                    self.error = f"Camera: {exc}"
                    self.cond.notify_all()
                end = time.time() + wait
                while time.time() < end and not self._idle(host):
                    time.sleep(0.5)
                wait = min(wait * 2, 60)

    def _stream(self, host):
        paths = [self.path] if self.path else PATHS
        res = conn = None
        for path in paths:
            conn = http.client.HTTPConnection(host.split(":")[0], PORT, timeout=10)
            try:
                conn.request("GET", path, headers={"Accept": "*/*"})
                res = conn.getresponse()
            except OSError as exc:
                conn.close()
                raise CameraError(f"can't reach the camera ({exc}). Is it set up on the printer?")
            if res.status == 200:
                self.path = path
                break
            conn.close()
            res = None
        if res is None:
            raise CameraError("the printer has no camera stream")
        try:
            self._read(res, host)
        finally:
            conn.close()

    def _read(self, res, host):
        """Read multipart JPEG parts: by Content-Length when given, else up to the next delimiter."""
        delimiter = None
        fp = _Prepend(b"", res.fp)     # lets us "un-read" a delimiter line
        while not self._idle(host):
            line = fp.readline(8192)
            if not line:
                raise CameraError("the camera closed the stream")
            line = line.rstrip(b"\r\n")
            if not line:
                continue
            if delimiter is None:
                if not line.startswith(b"--"):
                    raise CameraError("the camera sent something that is not a video stream")
                delimiter = line
            if line != delimiter:
                continue
            length = None
            while True:                                  # part headers
                h = fp.readline(8192)
                if not h:
                    raise CameraError("the camera closed the stream")
                h = h.strip()
                if not h:
                    break
                name, _, value = h.partition(b":")
                if name.strip().lower() == b"content-length":
                    try:
                        length = int(value)
                    except ValueError:
                        length = None
            if length is not None:
                if length > MAX_FRAME:
                    raise CameraError("picture too large")
                jpeg = fp.read(length)
            else:
                buf = b""
                while True:
                    chunk = fp.readline(65536)
                    if not chunk:
                        raise CameraError("the camera closed the stream")
                    if chunk.rstrip(b"\r\n") == delimiter:
                        break
                    buf += chunk
                    if len(buf) > MAX_FRAME:
                        raise CameraError("picture too large")
                jpeg = buf.rstrip(b"\r\n")
                fp.data = delimiter + b"\r\n"   # the next part starts with the line we just read
            if jpeg.startswith(b"\xff\xd8"):
                with self.cond:
                    self.frame, self.frame_at = jpeg, time.time()
                    self.frame_no += 1
                    self.error = None
                    self.cond.notify_all()


class _Prepend:
    """A file wrapper that returns some bytes before the real file."""

    def __init__(self, data, fp):
        self.data, self.fp = data, fp

    def readline(self, limit=-1):
        if self.data:
            i = self.data.find(b"\n")
            end = len(self.data) if i < 0 else i + 1
            out, self.data = self.data[:end], self.data[end:]
            return out
        return self.fp.readline(limit)

    def read(self, n):
        if self.data:
            out, self.data = self.data[:n], self.data[n:]
            if len(out) < n:
                out += self.fp.read(n - len(out))
            return out
        return self.fp.read(n)


camera = Camera()
