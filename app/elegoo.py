"""Talk to an Elegoo Centauri Carbon 2 on the home network.

Follows what Elegoo Slicer does (its open-source "elegoo-link" library,
src/lan/adapters/elegoo_fdm_cc2):

  * GET  http://PRINTER/system/info?X-Token=CODE     -> serial number ("sn")
  * PUT  http://PRINTER/upload  in 1 MB pieces        -> the G-code file
        headers Content-Range, X-File-Name, X-File-MD5, X-Token
  * MQTT on PRINTER:1883, user "elegoo", password CODE
        register on  elegoo/<sn>/api_register
        send to      elegoo/<sn>/<client>/api_request   {"id", "method", "params"}
        answers on   elegoo/<sn>/<client>/api_response
    methods: 1002 status, 2005 CANVAS status, 1020 start print

CODE is the printer's access code; printers without one use "123456".
Only the Python standard library is used (a tiny MQTT 3.1.1 client is below).
"""

import hashlib
import http.client
import json
import os
import random
import socket
import struct
import threading
import time
from contextlib import contextmanager
import uuid
from urllib.parse import quote

DEFAULT_CODE = "123456"
CHUNK = 1024 * 1024

ERRORS = {
    1000: "The printer refused the access code",
    1003: "The printer did not accept the request",
    1009: "The printer is busy",
    1021: "The printer could not find the uploaded file",
    1026: "The printer has no bed levelling data yet",
    109: "The printer reports filament ran out",
}

STATES = {0: "Starting up", 1: "Idle", 2: "Printing", 3: "Loading filament", 4: "Unloading filament",
          5: "Levelling the bed", 6: "Calibrating", 7: "Calibrating", 8: "Self check", 9: "Updating"}
SUB_STATES = {1045: "Heating nozzle", 1096: "Heating nozzle", 1405: "Heating bed", 1906: "Heating bed",
              2801: "Homing", 2802: "Homing", 2901: "Levelling", 2902: "Levelling", 2501: "Pausing",
              2502: "Paused", 2505: "Paused", 2401: "Resuming", 2077: "Finished", 2503: "Stopping",
              2504: "Stopped", 1081: "Receiving file", 1082: "Receiving file", 1086: "Receiving file"}


class PrinterError(Exception):
    pass


def code_of(cfg):
    return (cfg.get("access_code") or "").strip() or DEFAULT_CODE


def host_of(cfg):
    host = (cfg.get("host") or "").strip()
    if not host:
        raise PrinterError("Add your printer's IP address first")
    return host.replace("http://", "").rstrip("/")


# ---- HTTP --------------------------------------------------------------------

def _http(cfg, method, path, body=None, headers=None, timeout=10):
    host = host_of(cfg)
    try:
        conn = http.client.HTTPConnection(host, timeout=timeout)
        conn.request(method, path, body=body, headers=headers or {})
        res = conn.getresponse()
        data = res.read()
        conn.close()
    except OSError as exc:
        raise PrinterError(f"Can't reach the printer at {host} ({exc}). Is it on and on Wi-Fi?")
    if res.status == 401:
        raise PrinterError("The printer refused the access code")
    if res.status == 403:
        raise PrinterError("The printer refused the connection (access denied)")
    if res.status == 429:
        raise PrinterError("The printer is busy, try again in a moment")
    if res.status != 200:
        raise PrinterError(f"The printer answered with error {res.status}")
    try:
        return json.loads(data or b"{}")
    except ValueError:
        raise PrinterError("The printer sent an answer this app doesn't understand")


def system_info(cfg):
    code = code_of(cfg)
    data = _http(cfg, "GET", "/system/info?X-Token=" + quote(code), headers={"X-Token": code})
    err = data.get("error_code", 0)
    if err:
        raise PrinterError(ERRORS.get(err, f"Printer error {err}"))
    info = data.get("system_info") or {}
    if not info.get("sn"):
        raise PrinterError("The printer did not send its serial number")
    return info


def upload(cfg, path, name, progress=None):
    """Upload a file to the printer's own storage in 1 MB pieces."""
    code = code_of(cfg)
    md5 = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            md5.update(block)
    md5 = md5.hexdigest()
    total = os.path.getsize(path)
    host = host_of(cfg)
    conn = http.client.HTTPConnection(host, timeout=180)
    sent = 0
    try:
        with open(path, "rb") as f:
            while sent < total:
                block = f.read(CHUNK)
                headers = {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(block)),
                    "Content-Range": f"bytes {sent}-{sent + len(block) - 1}/{total}",
                    "X-File-Name": name,
                    "X-File-MD5": md5,
                    "X-Token": code,
                    "Accept": "application/json",
                }
                try:
                    conn.request("PUT", "/upload", body=block, headers=headers)
                    res = conn.getresponse()
                    body = res.read()
                except OSError as exc:
                    raise PrinterError(f"Upload to the printer failed ({exc})")
                if res.status == 401 or res.status == 403:
                    raise PrinterError("The printer refused the access code")
                if res.status != 200:
                    raise PrinterError(f"The printer answered the upload with error {res.status}")
                try:
                    err = json.loads(body).get("error_code", -1)
                except ValueError:
                    err = -1
                if err != 0:
                    raise PrinterError(ERRORS.get(err, f"Upload error {err} from the printer"))
                sent += len(block)
                if progress:
                    progress(sent, total)
    finally:
        conn.close()


# ---- a tiny MQTT 3.1.1 client --------------------------------------------------

def _varint(n):
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _s(text):
    b = text.encode()
    return struct.pack(">H", len(b)) + b


class Mqtt:
    def __init__(self, host, user, password, client_id, timeout=8):
        self.sock = socket.create_connection((host, 1883), timeout=timeout)
        self.buf = b""
        self.pid = 0
        payload = _s("MQTT") + bytes([4, 0xC2]) + struct.pack(">H", 60) + _s(client_id) + _s(user) + _s(password)
        self._send(0x10, payload)
        kind, body = self._packet(time.time() + timeout)
        if kind != 0x20 or len(body) < 2:
            raise PrinterError("The printer did not accept the connection")
        if body[1] in (4, 5):
            raise PrinterError("The printer refused the access code")
        if body[1] != 0:
            raise PrinterError(f"The printer refused the connection (code {body[1]})")

    def _send(self, head, payload):
        self.sock.sendall(bytes([head]) + _varint(len(payload)) + payload)

    def _read(self, n, deadline):
        while len(self.buf) < n:
            left = deadline - time.time()
            if left <= 0:
                raise socket.timeout()
            self.sock.settimeout(left)
            chunk = self.sock.recv(65536)
            if not chunk:
                raise PrinterError("The printer closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _packet(self, deadline):
        head = self._read(1, deadline)[0]
        mult, length = 1, 0
        while True:
            b = self._read(1, deadline)[0]
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        body = self._read(length, deadline)
        if head & 0xF0 == 0x30:
            return 0x30, (head, body)
        return head & 0xF0, body

    def subscribe(self, topics):
        self.pid += 1
        payload = struct.pack(">H", self.pid) + b"".join(_s(t) + b"\x00" for t in topics)
        self._send(0x82, payload)

    def publish(self, topic, message):
        self._send(0x30, _s(topic) + message.encode())

    def wait(self, topic, match=None, timeout=8):
        """Wait for a message on topic (and, if given, one that match() accepts)."""
        deadline = time.time() + timeout
        while True:
            try:
                kind, body = self._packet(deadline)
            except socket.timeout:
                return None
            if kind != 0x30:
                continue
            head, data = body
            n = struct.unpack(">H", data[:2])[0]
            got = data[2:2 + n].decode(errors="replace")
            rest = data[2 + n:]
            if head & 0x06:          # QoS 1/2 carry a packet id; acknowledge QoS 1
                packet_id = rest[:2]
                rest = rest[2:]
                if head & 0x06 == 0x02:
                    self._send(0x40, packet_id)
            if got != topic:
                continue
            try:
                msg = json.loads(rest)
            except ValueError:
                continue
            if match is None or match(msg):
                return msg

    def close(self):
        try:
            self._send(0xE0, b"")
            self.sock.close()
        except OSError:
            pass


class Session:
    """One registered connection to the printer. The printer only allows a few at once and
    forgets a client that stops sending PINGs, so the app keeps one (see session() below)."""

    def __init__(self, cfg, sn=None, client_id=None):
        self.cfg = cfg
        self.sn = sn or system_info(cfg)["sn"]
        self.client = client_id or f"1_PC_{random.randint(1000, 9999)}"
        self.request = self.client + "_req"
        self.dead = False
        self.next_id = random.randint(1000, 60000)
        try:
            self.mqtt = Mqtt(host_of(cfg).split(":")[0], "elegoo", code_of(cfg), self.client)
        except OSError as exc:
            raise PrinterError(f"Can't reach the printer's message service ({exc})")
        base = f"elegoo/{self.sn}/"
        self.reply_topic = base + self.client + "/api_response"
        self.mqtt.subscribe([self.reply_topic, base + "api_status", base + self.request + "/register_response"])
        self.mqtt.publish(base + "api_register", json.dumps({"client_id": self.client, "request_id": self.request}))
        reg = self.mqtt.wait(base + self.request + "/register_response",
                             lambda m: m.get("client_id") == self.client)
        if reg is None:
            self.mqtt.close()
            raise PrinterError("The printer did not answer (registration timed out)")
        if reg.get("error") != "ok":
            self.mqtt.close()
            if "too many" in str(reg.get("error")):
                raise PrinterError("Too many apps are connected to the printer. Close one and try again")
            raise PrinterError(f"The printer refused the connection: {reg.get('error')}")

    def call(self, method, params=None, timeout=10):
        self.next_id += 1
        rid = self.next_id
        try:
            self.mqtt.publish(f"elegoo/{self.sn}/{self.client}/api_request",
                              json.dumps({"id": rid, "method": method, "params": params or {}}))
            msg = self.mqtt.wait(self.reply_topic, lambda m: m.get("id") == rid, timeout)
        except (OSError, PrinterError) as exc:
            self.dead = True
            raise PrinterError(f"Lost the connection to the printer ({exc})")
        if msg is None:
            self.dead = True
            raise PrinterError("The printer did not answer in time")
        result = msg.get("result") or {}
        err = result.get("error_code", 0)
        if err:
            raise PrinterError(ERRORS.get(err, f"Printer error {err}"), err)
        return result

    def ping(self):
        """Keep the registration alive, as Elegoo's own apps do every 10 seconds."""
        try:
            self.mqtt.publish(f"elegoo/{self.sn}/{self.client}/api_request", json.dumps({"type": "PING"}))
            self.mqtt.wait(self.reply_topic, lambda m: False, 0.3)   # read and drop what has arrived
        except (OSError, PrinterError):
            self.dead = True

    def close(self):
        self.dead = True
        self.mqtt.close()


# The one shared connection: opened when needed, kept alive with PINGs, closed after IDLE seconds.
IDLE = 180
_link = {"session": None, "key": None, "used": 0.0, "pinger": False}
_link_lock = threading.RLock()


def _pinger():
    while True:
        time.sleep(10)
        with _link_lock:
            s = _link["session"]
            if s is None:
                continue
            if s.dead or time.time() - _link["used"] > IDLE:
                s.close()
                _link["session"] = None
            else:
                s.ping()


@contextmanager
def session(cfg, sn):
    key = (host_of(cfg), code_of(cfg), sn)
    with _link_lock:
        if not _link["pinger"]:
            _link["pinger"] = True
            threading.Thread(target=_pinger, daemon=True).start()
        s = _link["session"]
        if s is not None and (s.dead or _link["key"] != key):
            s.close()
            s = _link["session"] = None
        if s is None:
            s = Session(cfg, sn, cfg.get("client_id"))
            _link["session"], _link["key"] = s, key
        _link["used"] = time.time()
        try:
            yield s
        finally:
            _link["used"] = time.time()
            if s.dead:
                s.close()
                _link["session"] = None


def call(cfg, sn, method, params=None, timeout=10):
    """One request over the shared connection; if that connection had gone stale, reconnect once."""
    for attempt in (1, 2):
        with session(cfg, sn) as s:
            try:
                return s.call(method, params, timeout)
            except PrinterError:
                if not s.dead or attempt == 2:
                    raise


# ---- what the app uses --------------------------------------------------------

def describe(result, canvas):
    ms = result.get("machine_status") or {}
    ps = result.get("print_status") or {}
    state, sub = ms.get("status", -1), ms.get("sub_status", 0)
    text = STATES.get(state, "Busy")
    if state == 2:
        text = SUB_STATES.get(sub, "Printing")
    elif sub in SUB_STATES and state != 1:
        text = SUB_STATES[sub]
    out = {
        "state": state, "sub_state": sub, "text": text,
        "busy": state not in (1,) and not (state == 2 and sub in (2077, 2504)),
        "progress": ms.get("progress"),
        "file": ps.get("filename"),
        "layer": ps.get("current_layer"), "layers": ps.get("total_layer"),
        "remaining": ps.get("remaining_time_sec"),
    }
    trays = []
    info = (canvas or {}).get("canvas_info") or {}
    for c in info.get("canvas_list") or []:
        if not c.get("connected"):
            continue
        for t in c.get("tray_list") or []:
            trays.append({"canvas": c.get("canvas_id", 0), "tray": t.get("tray_id", 0),
                          "type": t.get("filament_type", ""), "name": t.get("filament_name", ""),
                          "brand": t.get("brand", ""), "color": t.get("filament_color", ""),
                          "status": t.get("status", 0)})
    out["trays"] = trays
    return out


def status(cfg):
    info = system_info(cfg)
    result = call(cfg, info["sn"], 1002)
    try:
        canvas = call(cfg, info["sn"], 2005)
    except PrinterError:
        canvas = None
    out = describe(result, canvas)
    out["name"] = info.get("host_name") or info.get("machine_name") or "Printer"
    out["model"] = info.get("machine_model") or info.get("model") or ""
    return out


CONTROLS = {"pause": 1021, "stop": 1022, "resume": 1023}


def control(cfg, action):
    if action not in CONTROLS:
        raise PrinterError("Unknown printer action")
    info = system_info(cfg)
    try:
        call(cfg, info["sn"], CONTROLS[action], {})
    except PrinterError as exc:
        if exc.args[1:] == (1001,):
            raise PrinterError(f"This printer doesn't accept '{action}' from the app. Use the printer's screen.")
        if exc.args[1:] == (1010,):
            raise PrinterError("The printer is not printing")
        raise
    return {"ok": True}


def send(cfg, path, name, start=True, level=False, plate="A", timelapse=False, slot_map=None, progress=None):
    """Upload the G-code and (optionally) start printing it. progress(stage, fraction)."""
    info = system_info(cfg)
    if start:
        st = describe(call(cfg, info["sn"], 1002), None)
        if st["busy"]:
            raise PrinterError(f"The printer is busy ({st['text']}). Try again when it is idle")
    upload(cfg, path, name, lambda done, total: progress and progress("upload", done / total))
    if not start:
        return {"started": False}
    if progress:
        progress("start", 1.0)
    params = {
        "storage_media": "local",
        "filename": name,
        "config": {
            "delay_video": bool(timelapse),
            "printer_check": bool(level),
            "print_layout": "B" if plate == "B" else "A",
            "bedlevel_force": False,
            "slot_map": [{"t": int(m["t"]), "canvas_id": int(m.get("canvas", 0)), "tray_id": int(m["tray"])}
                         for m in (slot_map or [])],
        },
    }
    try:
        call(cfg, info["sn"], 1020, params, timeout=20)
    except PrinterError as exc:
        if exc.args[1:] == (1026,):   # no levelling data yet: level first, as Elegoo Slicer does
            params["config"]["printer_check"] = True
            params["config"]["bedlevel_force"] = True
            call(cfg, info["sn"], 1020, params, timeout=20)
        else:
            raise
    return {"started": True}
