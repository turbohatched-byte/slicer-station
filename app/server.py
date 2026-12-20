"""Slicer Station app backend: slice on the server, from a phone.

Runs inside the linuxserver/orcaslicer image (the same image as the OrcaSlicer
browser desktop), so it uses that image's OrcaSlicer with its command line.
Only the Python standard library is used.

What it does
  * keeps projects (models + where they sit on the plate + settings) in /data/projects
  * turns uploaded 3MF / STEP / OBJ / AMF / ZIP files into plain meshes the phone can draw
  * lists every printer, process and filament profile OrcaSlicer ships with,
    plus the user presets saved in the OrcaSlicer browser desktop
  * slices with OrcaSlicer's command line, one job at a time
  * reads the G-code into a compact layer preview for the phone

Every /api/app/ request needs the same login as the slicers (HTTP Basic auth).
"""

import array
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import elegoo
from camera import camera, CameraError
from opc import read_opc
from threemf import Bad3MF, read_3mf

# ---- settings --------------------------------------------------------------

ORCA = os.environ.get("ORCA_BIN", "/opt/orcaslicer/AppRun")
ORCA_PROFILES = os.environ.get("ORCA_PROFILES", "/opt/orcaslicer/resources/profiles")
DATA = os.environ.get("APP_DATA", "/data")
PRINTS_DIR = os.environ.get("PRINTS_DIR", "/prints")
GUI_USER_DIR = os.environ.get("GUI_USER_DIR", "/gui-user")  # OrcaSlicer desktop's user presets (read only)
USER = os.environ.get("SLICER_USER", "")
PASSWORD = os.environ.get("SLICER_PASSWORD", "")
MAX_UPLOAD = int(os.environ.get("MAX_UPLOAD_MB", "300")) * 1024 * 1024
SLICE_TIMEOUT = int(os.environ.get("SLICE_TIMEOUT_MIN", "30")) * 60
PORT = int(os.environ.get("APP_PORT", "8002"))

DATADIR = os.path.join(DATA, "orca")          # OrcaSlicer's data folder for command-line runs
PROJECTS = os.path.join(DATA, "projects")
CACHE = os.path.join(DATA, "cache")
APP_PRESETS = os.path.join(DATADIR, "user", "default")
EXPECTED = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()

MODEL_EXTS = {".stl", ".3mf", ".obj", ".step", ".stp", ".amf", ".zip"}
CONVERT_EXTS = {".3mf", ".obj", ".step", ".stp", ".amf"}

DEFAULT_PRINTER = "Elegoo Centauri Carbon 2 0.4 nozzle"
DEFAULT_PROCESS = "0.20mm Standard @Elegoo CC2 0.4 nozzle"
DEFAULT_FILAMENT = "Elegoo PLA @ECC2"
SLOT_COLORS = ["#F2A33A", "#2BB673", "#6AA9FF", "#E5534B"]

# Preview line types; the phone has the same list (app.js FEATURES).
FEATURES = [
    "Outer wall", "Inner wall", "Overhang wall", "Sparse infill", "Internal solid infill",
    "Solid infill", "Top surface", "Bottom surface", "Bridge", "Internal Bridge", "Gap infill",
    "Skirt", "Brim", "Support", "Support interface", "Support transition", "Prime tower",
    "Ironing", "Custom", "Other",
]
FEATURE_ID = {name.lower(): i for i, name in enumerate(FEATURES)}

slice_lock = threading.Lock()   # one slice at a time keeps the server responsive
project_locks = {}
project_locks_guard = threading.Lock()
jobs = {}                        # project id -> job status dict
catalog_lock = threading.Lock()
catalog_cache = {"data": None}
resolve_cache = {}
print_jobs = {}                  # project id -> send-to-printer status dict
printer_lock = threading.Lock()  # one conversation with the printer at a time


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


def project_lock(pid):
    with project_locks_guard:
        return project_locks.setdefault(pid, threading.Lock())


# ---- meshes ----------------------------------------------------------------

def read_stl(data):
    """Return a flat array('f') of triangle vertices (9 floats per triangle)."""
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + n * 50 == len(data):
            out = array.array("f")
            for rec in struct.iter_unpack("<12fH", memoryview(data)[84:84 + n * 50]):
                out.extend(rec[3:12])
            return out
    text = data.decode("latin-1")
    if "vertex" not in text:
        raise ValueError("This STL file has no triangles")
    nums = re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", text)
    out = array.array("f")
    for x, y, z in nums:
        out.extend((float(x), float(y), float(z)))
    if len(out) % 9:
        raise ValueError("This STL file is damaged")
    return out


def write_stl(path, verts):
    n = len(verts) // 9
    with open(path, "wb") as f:
        f.write(b"Slicer Station".ljust(80, b" "))
        f.write(struct.pack("<I", n))
        pack = struct.Struct("<12fH").pack
        v = verts
        for t in range(n):
            i = t * 9
            ax, ay, az, bx, by, bz, cx, cy, cz = v[i:i + 9]
            ux, uy, uz = bx - ax, by - ay, bz - az
            wx, wy, wz = cx - ax, cy - ay, cz - az
            nx, ny, nz = uy * wz - uz * wy, uz * wx - ux * wz, ux * wy - uy * wx
            ln = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            f.write(pack(nx / ln, ny / ln, nz / ln, ax, ay, az, bx, by, bz, cx, cy, cz, 0))


def bbox(verts):
    xs, ys, zs = verts[0::3], verts[1::3], verts[2::3]
    return [min(xs), min(ys), min(zs)], [max(xs), max(ys), max(zs)]


def normalize(verts):
    """Move a mesh so it is centred on X/Y and sits on Z=0. Returns its size."""
    lo, hi = bbox(verts)
    cx, cy, cz = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, lo[2]
    out = array.array("f", verts)
    for i in range(0, len(out), 3):
        out[i] -= cx
        out[i + 1] -= cy
        out[i + 2] -= cz
    return out, [hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]]


def matrix(pos, quat, scale):
    """4x4 matrix (row major) = translate * rotate * scale, the same as three.js compose()."""
    x, y, z, w = quat
    sx, sy, sz = scale
    x2, y2, z2 = x + x, y + y, z + z
    xx, xy, xz = x * x2, x * y2, x * z2
    yy, yz, zz = y * y2, y * z2, z * z2
    wx, wy, wz = w * x2, w * y2, w * z2
    return [
        [(1 - (yy + zz)) * sx, (xy - wz) * sy, (xz + wy) * sz, pos[0]],
        [(xy + wz) * sx, (1 - (xx + zz)) * sy, (yz - wx) * sz, pos[1]],
        [(xz - wy) * sx, (yz + wx) * sy, (1 - (xx + yy)) * sz, pos[2]],
    ]


def transform(verts, m):
    out = array.array("f", bytes(len(verts) * 4))
    a, b, c, d = m[0]
    e, f, g, h = m[1]
    i, j, k, l = m[2]
    for n in range(0, len(verts), 3):
        x, y, z = verts[n], verts[n + 1], verts[n + 2]
        out[n] = a * x + b * y + c * z + d
        out[n + 1] = e * x + f * y + g * z + h
        out[n + 2] = i * x + j * y + k * z + l
    # Never leave a model floating or sunk into the bed.
    zmin = min(out[2::3])
    if abs(zmin) > 1e-6:
        for n in range(2, len(out), 3):
            out[n] -= zmin
    return out


# ---- OrcaSlicer command line ----------------------------------------------

PAINT_RE = re.compile(r"[0-9A-F]{1,20000}")


def write_3mf(path, objects):
    """A plain 3MF for OrcaSlicer, vertices already on the plate. Each object is a dict:
    name, verts (9 floats per triangle), paint, slot (filament number, 1-based) and parts:
    None, or [(triangle count, filament number)] in triangle order for a model made of
    parts in different filaments (from a multi-colour 3MF). Parts become OrcaSlicer parts.

    paint = {"supports": {triangle index: code}, "seam": {...}} with OrcaSlicer's own
    per-triangle codes (hex, as its TriangleSelector writes them: "4" add, "8" block,
    longer codes for triangles split into smaller painted pieces).
    Shared corners are merged so the mesh stays closed, as when OrcaSlicer reads an STL.
    """
    out = ['<?xml version="1.0" encoding="UTF-8"?>\n'
           '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
           '<resources>\n']

    def mesh(verts, first, count, sup, seam):
        index, vout, tout = {}, [], []
        for t in range(first, first + count):
            ids = []
            for k in range(3):
                key = tuple(verts[t * 9 + k * 3: t * 9 + k * 3 + 3])
                i = index.get(key)
                if i is None:
                    i = index[key] = len(index)
                    vout.append('<vertex x="%.6g" y="%.6g" z="%.6g"/>' % key)
                ids.append(i)
            if len(set(ids)) < 3:
                continue                   # a triangle with no area
            attrs = ""
            code = sup.get(str(t))
            if code and PAINT_RE.fullmatch(code):
                attrs += f' paint_supports="{code}"'
            code = seam.get(str(t))
            if code and PAINT_RE.fullmatch(code):
                attrs += f' paint_seam="{code}"'
            tout.append(f'<triangle v1="{ids[0]}" v2="{ids[1]}" v3="{ids[2]}"{attrs}/>')
        return "<mesh><vertices>\n" + "\n".join(vout) + "\n</vertices><triangles>\n" + "\n".join(tout) + "\n</triangles></mesh>"

    next_id = 1
    top = []        # (object id, slot, [(part id, slot)])
    for obj in objects:
        verts, paint = obj["verts"], obj.get("paint") or {}
        sup, seam = paint.get("supports") or {}, paint.get("seam") or {}
        ntri = len(verts) // 9
        safe = re.sub(r'[<>&"]', "", obj["name"])[:80]
        parts = obj.get("parts")
        if parts and len(parts) > 1 and sum(n for n, _ in parts) == ntri:
            ids, first = [], 0
            for n, slot in parts:
                pid = next_id
                next_id += 1
                out.append(f'<object id="{pid}" type="model">{mesh(verts, first, n, sup, seam)}</object>\n')
                ids.append((pid, slot))
                first += n
            oid = next_id
            next_id += 1
            out.append(f'<object id="{oid}" name="{safe}" type="model"><components>'
                       + "".join(f'<component objectid="{pid}"/>' for pid, _ in ids) + "</components></object>\n")
            top.append((oid, obj["slot"], ids))
        else:
            oid = next_id
            next_id += 1
            out.append(f'<object id="{oid}" name="{safe}" type="model">{mesh(verts, 0, ntri, sup, seam)}</object>\n')
            top.append((oid, obj["slot"], []))
    out.append("</resources>\n<build>\n")
    for oid, _, _ in top:
        out.append(f'<item objectid="{oid}"/>\n')
    out.append("</build>\n</model>\n")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
                   'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        z.writestr("3D/3dmodel.model", "".join(out))
        # which filament each object / part uses (the command line can't set this for a 3MF)
        cfg = ['<?xml version="1.0" encoding="UTF-8"?>\n<config>\n']
        for oid, slot, ids in top:
            cfg.append(f'<object id="{oid}"><metadata key="extruder" value="{int(slot)}"/>')
            for pid, pslot in ids:
                cfg.append(f'<part id="{pid}" subtype="normal_part"><metadata key="extruder" value="{int(pslot)}"/></part>')
            cfg.append("</object>\n")
        cfg.append("</config>\n")
        z.writestr("Metadata/model_settings.config", "".join(cfg))


def run_orca(args, cwd, timeout=600):
    cmd = [ORCA, "--datadir", DATADIR] + args
    log("orca", " ".join(a if len(a) < 80 else a[:77] + "..." for a in args))
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, "LC_ALL": "C"})
    result = {}
    rpath = os.path.join(cwd, "out", "result.json")
    if not os.path.exists(rpath):
        rpath = os.path.join(cwd, "result.json")
    if os.path.exists(rpath):
        try:
            with open(rpath) as f:
                result = json.load(f)
        except ValueError:
            pass
    return proc, result


def orca_problem(proc, result):
    """A short, readable reason for a failed OrcaSlicer run."""
    lines = [l.strip() for l in (proc.stderr + "\n" + proc.stdout).splitlines()]
    useful = [l for l in lines if l and not l.startswith(("run found error", "operator()"))
              and "boost::" not in l and len(l) < 400]
    msg = result.get("error_string") or ""
    detail = useful[-1] if useful else ""
    if detail and detail not in msg:
        msg = (msg + " " + detail).strip()
    return msg or f"OrcaSlicer stopped with code {proc.returncode}"


def prepare_datadir():
    """Copy OrcaSlicer's profile packs into the data folder the command line uses."""
    system = os.path.join(DATADIR, "system")
    os.makedirs(system, exist_ok=True)
    for name in os.listdir(ORCA_PROFILES):
        if name.endswith(".opc"):
            src, dst = os.path.join(ORCA_PROFILES, name), os.path.join(system, name)
            if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src) \
                    or os.path.getmtime(dst) < os.path.getmtime(src):
                shutil.copy2(src, dst)
    for kind in ("machine", "process", "filament"):
        os.makedirs(os.path.join(APP_PRESETS, kind), exist_ok=True)


def orca_version():
    try:
        out = subprocess.run([ORCA, "--help"], capture_output=True, text=True, timeout=60).stdout
        m = re.search(r"OrcaSlicer-([\w.\-]+)", out)
        return m.group(1) if m else "unknown"
    except Exception:
        return "unknown"


def gui_user_presets():
    """User presets saved in the OrcaSlicer browser desktop, by type."""
    found = {"machine": [], "process": [], "filament": []}
    if not os.path.isdir(GUI_USER_DIR):
        return found
    for account in sorted(os.listdir(GUI_USER_DIR)):
        for kind in found:
            folder = os.path.join(GUI_USER_DIR, account, kind)
            if not os.path.isdir(folder):
                continue
            for fn in sorted(os.listdir(folder)):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(folder, fn)) as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    continue
                if data.get("name") and data.get("inherits"):
                    found[kind].append(data)
    return found


VERSION_STAMP = "2.5.4.0"


def write_app_preset(kind, name, data):
    data = dict(data)
    data.update({"type": kind, "name": name, "from": "User", "version": data.get("version") or VERSION_STAMP})
    data.pop("setting_id", None)
    data.pop("base_id", None)
    path = os.path.join(APP_PRESETS, kind, safe_file(name) + ".json")
    with open(path, "w") as f:
        json.dump(data, f, indent=1)
    return path


def safe_file(name):
    return re.sub(r"[^\w.\- @()+]+", "_", name)[:150]


def build_catalog():
    """List every profile OrcaSlicer ships, read from its profile packs, plus your own presets."""
    prepare_datadir()
    version = orca_version()
    packs = {}
    for fn in sorted(os.listdir(ORCA_PROFILES)):
        if fn.endswith(".opc"):
            try:
                d = read_opc(os.path.join(ORCA_PROFILES, fn))
                packs[d["vendor"]] = d
            except Exception as exc:
                log(f"Skipped profile pack {fn}: {exc}")
    if not packs:
        raise RuntimeError("Couldn't read any OrcaSlicer profiles")
    library = packs.get("OrcaFilamentLibrary", {"filament": []})
    index = {(v, kind): {e["name"]: e for e in d[kind]} for v, d in packs.items()
             for kind in ("machine", "process", "filament")}
    lib_index = {e["name"]: e for e in library["filament"]}

    def lookup(vendor, kind, name, key):
        """A setting as the profile resolves it: its own value, or the nearest parent's."""
        seen = 0
        e = index[(vendor, kind)].get(name) or (lib_index.get(name) if kind == "filament" else None)
        while e is not None and seen < 30:
            if key in e["config"]:
                return e["config"][key]
            parent = e["inherits"]
            if not parent:
                return None
            e = index[(vendor, kind)].get(parent) or (lib_index.get(parent) if kind == "filament" else None)
            seen += 1
        return None

    def as_list(v):
        return v if isinstance(v, list) else ([] if v in (None, "") else [v])

    out = {"machine": [], "process": [], "filament": [], "version": version}
    for vendor, d in packs.items():
        for kind in ("machine", "process", "filament"):
            for e in d[kind]:
                if e["instantiation"] == "false":
                    continue
                family = os.path.dirname(e["sub_path"].replace(kind + "/", "", 1)) if e["sub_path"] else ""
                item = {"name": e["name"], "vendor": vendor, "family": family}
                if kind == "machine":
                    noz = as_list(lookup(vendor, kind, e["name"], "nozzle_diameter"))
                    item.update({
                        "model": lookup(vendor, kind, e["name"], "printer_model") or "",
                        "nozzle": f"{noz[0]:g}" if noz and isinstance(noz[0], float) else "",
                        "notes": lookup(vendor, kind, e["name"], "printer_notes") or "",
                        "default_process": lookup(vendor, kind, e["name"], "default_print_profile") or "",
                        "default_filaments": as_list(lookup(vendor, kind, e["name"], "default_filament_profile")),
                    })
                else:
                    item["compat"] = as_list(lookup(vendor, kind, e["name"], "compatible_printers"))
                    item["cond"] = lookup(vendor, kind, e["name"], "compatible_printers_condition") or ""
                    if kind == "filament":
                        item["type"] = (as_list(lookup(vendor, kind, e["name"], "filament_type")) or [""])[0]
                out[kind].append(item)

    by_name = {kind: {p["name"]: p for p in out[kind]} for kind in ("machine", "process", "filament")}
    for kind, items in gui_user_presets().items():
        for data in items:
            parent = by_name[kind].get(data["inherits"])
            if not parent:
                continue
            item = dict(parent, name=data["name"], user=True, inherits=data["inherits"])
            out[kind].append(item)
    return out


_COND_TERM = re.compile(r"(\w+)(?:\[(\d+)\])?\s*(=~|!~)\s*/((?:\\/|[^/])*)/"
                        r"|(\w+)(?:\[(\d+)\])?\s*(==|!=|<=|>=|<|>)\s*(\"[^\"]*\"|[-\d.]+)")


def condition_holds(cond, machine):
    """Evaluate a profile's compatible_printers_condition for a printer.

    OrcaSlicer's profiles only use printer_notes regexes and nozzle_diameter
    comparisons joined with and/or/not; anything else counts as "doesn't suit".
    """
    values = {"printer_notes": machine.get("notes", ""), "nozzle_diameter": machine.get("nozzle", ""),
              "printer_model": machine.get("model", "")}

    def term(m):
        if m.group(1):
            text = str(values.get(m.group(1), ""))
            try:
                found = re.search(m.group(4).replace("\\/", "/"), text, re.S) is not None
            except re.error:
                return " False "
            return f" {found if m.group(3) == '=~' else not found} "
        key, op, lit = m.group(5), m.group(7), m.group(8)
        have = values.get(key, "")
        try:
            a, b = float(have), float(lit)
        except ValueError:
            a, b = str(have), lit.strip('"')
        ok = {"==": a == b, "!=": a != b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        return f" {ok} "

    expr = _COND_TERM.sub(term, cond)
    if not re.fullmatch(r"[\s()]*((True|False|and|or|not)[\s()]*)*", expr):
        return False
    try:
        return bool(eval(expr, {"__builtins__": {}}, {}))
    except Exception:
        return False


def catalog():
    with catalog_lock:
        if catalog_cache["data"] is None:
            catalog_cache["data"] = build_catalog()
        return catalog_cache["data"]


def machine_record(printer):
    for m in catalog()["machine"]:
        if m["name"] == printer:
            return m
    return None


def suits(item, machine):
    system_name = machine.get("inherits") or machine["name"]
    if item["compat"]:
        return system_name in item["compat"]
    if item["cond"]:
        return condition_holds(item["cond"], machine)
    return True


def choices_for(printer):
    """Processes and filaments that suit a printer, its own defaults first."""
    cat = catalog()
    mach = machine_record(printer) or machine_record(DEFAULT_PRINTER) or cat["machine"][0]
    vendor = mach["vendor"]
    processes = [p for p in cat["process"] if p["vendor"] == vendor and suits(p, mach)]
    first = mach.get("default_process")
    processes.sort(key=lambda p: (not p.get("user"), p["name"] != first, p["name"]))
    defaults = set(mach.get("default_filaments") or [])

    def rank(p):
        if p.get("user"):
            return 0
        if p["name"] in defaults:
            return 1
        if p["vendor"] == vendor:
            return 2
        return 3 if p["name"].startswith("Generic") else 4

    filaments = [p for p in cat["filament"]
                 if p["vendor"] in (vendor, "OrcaFilamentLibrary") and suits(p, mach)]
    filaments.sort(key=lambda p: (rank(p), p["name"]))
    # Some printers name a default that no longer exists; fall back sensibly.
    names = [p["name"] for p in processes]
    if mach.get("default_process") not in names:
        mach = dict(mach, default_process=next(
            (n for n in names if "0.20mm Standard" in n), next((n for n in names if "Standard" in n), names[0] if names else "")))
    fnames = {p["name"] for p in filaments}
    if not any(f in fnames for f in mach.get("default_filaments") or []):
        pla = [p["name"] for p in filaments if p.get("type") == "PLA"]
        mach = dict(mach, default_filaments=[(pla or [p["name"] for p in filaments] or [""])[0]])
    return mach, processes, filaments


def preset_ref(kind, name):
    """What our app preset should contain to start from the named preset."""
    for p in catalog()[kind]:
        if p["name"] == name and p.get("user"):
            for data in gui_user_presets()[kind]:
                if data["name"] == name:
                    keep = {k: v for k, v in data.items()
                            if k not in ("name", "type", "from", "setting_id", "base_id", "user_id", "updated_time")}
                    return keep
    return {"inherits": name}


def known(kind, name):
    return any(p["name"] == name for p in catalog()[kind])


# ---- settings -> preset files ----------------------------------------------

PROCESS_KEYS = {
    # setting name in the app : (OrcaSlicer key, how to write it)
    "layer_height": ("layer_height", lambda v: f"{float(v):g}"),
    "infill": ("sparse_infill_density", lambda v: f"{max(0, min(100, int(float(v))))}%"),
    "walls": ("wall_loops", lambda v: str(max(1, min(20, int(float(v)))))),
    "supports": ("enable_support", lambda v: "1" if v else "0"),
    "support_type": ("support_type", lambda v: v if v in ("normal(auto)", "tree(auto)", "normal(manual)", "tree(manual)") else "tree(auto)"),
    "brim": ("brim_type", lambda v: v if v in ("auto_brim", "no_brim", "outer_only") else "auto_brim"),
}


def app_presets(settings):
    """Write the machine, process and filament presets for one slice. Returns paths."""
    printer = settings.get("printer") or DEFAULT_PRINTER
    process = settings.get("process") or DEFAULT_PROCESS
    for kind, name in (("machine", printer), ("process", process)):
        if not known(kind, name):
            raise ValueError(f"Profile not found: {name}")
    machine_path = write_app_preset("machine", "Slicer Station printer", preset_ref("machine", printer))

    proc = preset_ref("process", process)
    for key, value in (settings.get("overrides") or {}).items():
        if key in PROCESS_KEYS and value not in (None, ""):
            okey, fmt = PROCESS_KEYS[key]
            proc[okey] = fmt(value)
    # Our own copy is a user preset, so it must name a printer it suits.
    proc.pop("compatible_printers", None)
    proc["compatible_printers_condition"] = ""
    process_path = write_app_preset("process", "Slicer Station process", proc)

    fil_paths = []
    slots = settings.get("filaments") or [{"name": DEFAULT_FILAMENT, "color": SLOT_COLORS[0]}]
    for i, slot in enumerate(slots[:16]):
        name = slot.get("name") or DEFAULT_FILAMENT
        if not known("filament", name):
            raise ValueError(f"Filament profile not found: {name}")
        fil = preset_ref("filament", name)
        if re.fullmatch(r"#[0-9A-Fa-f]{6}", slot.get("color") or ""):
            fil["filament_colour"] = [slot["color"].upper()]
        fil.pop("compatible_printers", None)
        fil["compatible_printers_condition"] = ""
        label = re.sub(r"\s*@.*$", "", name)
        fil_paths.append(write_app_preset("filament", f"{label} (slot {i + 1})", fil))
    return machine_path, process_path, fil_paths


def resolve(settings):
    """Full OrcaSlicer settings for a choice of printer/process/filaments (cached)."""
    key = hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    if key in resolve_cache:
        return resolve_cache[key]
    with slice_lock:
        m, p, fils = app_presets(settings)
        tmp = tempfile.mkdtemp(prefix="resolve-", dir=CACHE)
        try:
            out = os.path.join(tmp, "s.json")
            proc, result = run_orca(["--load-settings", f"{m};{p}", "--load-filaments", ";".join(fils),
                                     "--export-settings", out], tmp, timeout=300)
            if not os.path.exists(out):
                raise ValueError(orca_problem(proc, result))
            with open(out) as f:
                full = json.load(f)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def first(k, default=""):
        v = full.get(k, default)
        return v[0] if isinstance(v, list) and v else v

    def pts(k):
        out = []
        for item in full.get(k) or []:
            try:
                x, y = item.split("x")
                out.append([float(x), float(y)])
            except ValueError:
                pass
        return out

    info = {
        "bed": pts("printable_area") or [[0, 0], [256, 0], [256, 256], [0, 256]],
        "exclude": pts("bed_exclude_area"),
        "height": float(first("printable_height", 250) or 250),
        "nozzle": first("nozzle_diameter"),
        "printer_model": full.get("printer_model", ""),
        "process": {
            "layer_height": float(first("layer_height", 0.2) or 0.2),
            "infill": int(float(str(first("sparse_infill_density", "15%")).rstrip("%") or 15)),
            "walls": int(float(first("wall_loops", 2) or 2)),
            "supports": str(first("enable_support", "0")) == "1",
            "support_type": first("support_type", "tree(auto)"),
            "brim": first("brim_type", "auto_brim"),
        },
        "filament": [
            {"type": t, "color": c, "temp": n}
            for t, c, n in zip(full.get("filament_type") or [], full.get("filament_colour") or [],
                               full.get("nozzle_temperature") or [])
        ],
    }
    resolve_cache[key] = info
    return info


# ---- G-code: estimates, thumbnail and layer preview ------------------------

def gcode_summary(path):
    """Read OrcaSlicer's own estimate lines from a G-code file."""
    info = {}
    with open(path, errors="replace") as f:
        for line in f:
            if not line.startswith(";"):
                continue
            m = re.match(r"; (estimated printing time \(normal mode\)|total filament used \[g\]|"
                         r"filament used \[mm\]|filament used \[g\]|total filament cost|total layers count|"
                         r"filament_type|filament_colour|filament_settings_id|printer_settings_id) = (.*)", line)
            if m:
                info[m.group(1)] = m.group(2).strip()
    return info


def finish_gcode(gcode_path, png_bytes, size, colors):
    """Add a preview picture (the printer screen shows it) and the chosen filament colours.

    OrcaSlicer's command line ignores colours in filament presets, so they are
    written into the settings section at the end of the file, where printers read them.
    """
    block = ""
    if png_bytes:
        b64 = base64.b64encode(png_bytes).decode()
        lines = [f"; thumbnail begin {size}x{size} {len(b64)}"]
        lines += ["; " + b64[i:i + 78] for i in range(0, len(b64), 78)]
        lines.append("; thumbnail end")
        block = "; THUMBNAIL_BLOCK_START\n" + "\n".join(lines) + "\n; THUMBNAIL_BLOCK_END\n\n"
    colour_line = "; filament_colour = " + ";".join(colors) + "\n" if colors else None
    tmp = gcode_path + ".tmp"
    with open(gcode_path, errors="surrogateescape") as src, open(tmp, "w", errors="surrogateescape") as dst:
        for line in src:
            if colour_line and line.startswith("; filament_colour = "):
                line = colour_line
            dst.write(line)
            if block and line.startswith("; HEADER_BLOCK_END"):
                dst.write("\n" + block)
                block = ""
    os.replace(tmp, gcode_path)


def build_preview(gcode_path, out_path):
    """Turn the extrusion moves of a G-code file into a compact binary preview.

    Layout (little endian): b"SSPV", u32 version=1, u32 segments, u32 layers,
    f32 z[layers], u32 start[layers+1], f32 xyz[segments*6], u8 feature[segments],
    u8 tool[segments].
    """
    pos = array.array("f")
    feat = array.array("B")
    tool_arr = array.array("B")
    layer_z, layer_start = [], []
    x = y = z = 0.0
    abs_xyz, abs_e = True, False
    e = 0.0
    cur_feat = FEATURE_ID["other"]
    tool = 0
    in_layer = False

    def new_layer(zv):
        if layer_start and layer_start[-1] == len(feat):   # previous layer is empty: reuse it
            layer_z[-1] = zv
            return
        layer_z.append(zv)
        layer_start.append(len(feat))

    with open(gcode_path, errors="replace") as f:
        for raw in f:
            if raw[0] == ";":
                # Most printers get ";TYPE:" / ";LAYER_CHANGE" / ";Z:"; Bambu-style G-code
                # spells them "; FEATURE:" / "; CHANGE_LAYER" / "; Z_HEIGHT:".
                tag = raw[1:].lstrip()
                if tag.startswith("TYPE:") or tag.startswith("FEATURE:"):
                    cur_feat = FEATURE_ID.get(tag.split(":", 1)[1].strip().lower(), FEATURE_ID["other"])
                elif tag.startswith("LAYER_CHANGE") or tag.startswith("CHANGE_LAYER") or raw.startswith(";LAYER:"):
                    in_layer = True
                    new_layer(z)
                elif tag.startswith("Z:") or tag.startswith("Z_HEIGHT:"):
                    try:
                        z = float(tag.split(":", 1)[1])
                        if layer_z:
                            layer_z[-1] = z
                    except ValueError:
                        pass
                continue
            line = raw.split(";", 1)[0].strip()
            if not line:
                continue
            words = line.split()
            cmd = words[0].upper()
            if cmd in ("G0", "G1", "G2", "G3"):
                nx, ny, nz, de = x, y, z, 0.0
                ii = jj = 0.0
                for w in words[1:]:
                    k = w[0].upper()
                    try:
                        v = float(w[1:])
                    except ValueError:
                        continue
                    if k == "X":
                        nx = v if abs_xyz else x + v
                    elif k == "Y":
                        ny = v if abs_xyz else y + v
                    elif k == "Z":
                        nz = v if abs_xyz else z + v
                    elif k == "E":
                        if abs_e:
                            de, e = v - e, v
                        else:
                            de = v
                    elif k == "I":
                        ii = v
                    elif k == "J":
                        jj = v
                if de > 0 and in_layer and (nx != x or ny != y):
                    if not layer_start:
                        new_layer(nz)
                    if cmd in ("G2", "G3"):
                        cx, cy = x + ii, y + jj
                        a0 = math.atan2(y - cy, x - cx)
                        a1 = math.atan2(ny - cy, nx - cx)
                        r = math.hypot(x - cx, y - cy)
                        if cmd == "G2" and a1 >= a0:
                            a1 -= 2 * math.pi
                        if cmd == "G3" and a1 <= a0:
                            a1 += 2 * math.pi
                        steps = max(2, min(64, int(abs(a1 - a0) * r / 0.8)))
                        px, py = x, y
                        for s in range(1, steps + 1):
                            a = a0 + (a1 - a0) * s / steps
                            qx, qy = (cx + r * math.cos(a), cy + r * math.sin(a)) if s < steps else (nx, ny)
                            pos.extend((px, py, nz, qx, qy, nz))
                            feat.append(cur_feat)
                            tool_arr.append(tool)
                            px, py = qx, qy
                    else:
                        pos.extend((x, y, nz, nx, ny, nz))
                        feat.append(cur_feat)
                        tool_arr.append(tool)
                x, y, z = nx, ny, nz
            elif cmd == "G90":
                abs_xyz = True
            elif cmd == "G91":
                abs_xyz = False
            elif cmd == "M82":
                abs_e = True
            elif cmd == "M83":
                abs_e = False
            elif cmd == "G92":
                for w in words[1:]:
                    if w[0].upper() == "E":
                        try:
                            e = float(w[1:])
                        except ValueError:
                            pass
            elif cmd[0] == "T" and cmd[1:].isdigit():
                tool = min(255, int(cmd[1:]))

    layer_start.append(len(feat))
    n = len(feat)
    with open(out_path, "wb") as out:
        out.write(b"SSPV" + struct.pack("<III", 1, n, len(layer_z)))
        out.write(array.array("f", layer_z).tobytes())
        out.write(array.array("I", layer_start).tobytes())
        out.write(pos.tobytes())
        out.write(feat.tobytes())
        out.write(tool_arr.tobytes())
    return n, len(layer_z)


# ---- projects --------------------------------------------------------------

def pdir(pid):
    if not re.fullmatch(r"[a-f0-9]{12}", pid or ""):
        raise KeyError(pid)
    path = os.path.join(PROJECTS, pid)
    if not os.path.isdir(path):
        raise KeyError(pid)
    return path


def load_project(pid):
    with open(os.path.join(pdir(pid), "project.json")) as f:
        return norm_project(json.load(f))


MAX_PLATES = 20


def norm_project(p):
    """Fill in plate fields. Each object sits on a plate (0-based); each plate has its own slice
    in p["slices"]; p["slice"] is the slice of the open plate p["plate"]."""
    if "slices" not in p:   # projects from before plates had one "slice"
        p["slices"] = {"0": p["slice"]} if p.get("slice") else {}
    p["plates"] = max(1, min(MAX_PLATES, int(p.get("plates") or 1)))
    for o in p.get("objects", []):
        o["plate"] = max(0, min(p["plates"] - 1, int(o.get("plate") or 0)))
    p["plate"] = max(0, min(p["plates"] - 1, int(p.get("plate") or 0)))
    p["slices"] = {k: v for k, v in p["slices"].items() if v and k.isdigit() and int(k) < p["plates"]}
    p["slice"] = p["slices"].get(str(p["plate"]))
    return p


def plate_of(project, q):
    """The plate a request is about: ?plate=N, else the open plate."""
    try:
        n = int(q.get("plate", project["plate"]))
    except ValueError:
        raise ValueError("Bad plate number")
    if not 0 <= n < project["plates"]:
        raise ValueError("That plate doesn't exist any more")
    return n


def out_dir(pid, n):
    return os.path.join(pdir(pid), "output" if n == 0 else f"output-{n + 1}")


def drop_slice(project, n):
    project["slices"].pop(str(n), None)
    if n == project["plate"]:
        project["slice"] = None


def save_project(project):
    path = os.path.join(PROJECTS, project["id"], "project.json")
    project["updated"] = time.time()
    norm_project(project)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(project, f, indent=1)
    os.replace(tmp, path)


def default_settings():
    return {
        "printer": DEFAULT_PRINTER,
        "process": DEFAULT_PROCESS,
        "filaments": [{"name": DEFAULT_FILAMENT, "color": SLOT_COLORS[0]}],
        "overrides": {},
    }


def new_project(name):
    pid = uuid.uuid4().hex[:12]
    path = os.path.join(PROJECTS, pid)
    os.makedirs(os.path.join(path, "meshes"))
    last = last_settings()
    project = {"id": pid, "name": name or "Untitled", "created": time.time(), "updated": time.time(),
               "objects": [], "settings": last or default_settings(), "slice": None,
               "slices": {}, "plates": 1, "plate": 0}
    save_project(project)
    return project


def last_settings():
    """Settings of the most recently changed project, so new projects start the same."""
    best = None
    if not os.path.isdir(PROJECTS):
        return None
    for pid in os.listdir(PROJECTS):
        try:
            p = load_project(pid)
        except (KeyError, OSError, ValueError):
            continue
        if best is None or p.get("updated", 0) > best.get("updated", 0):
            best = p
    if best:
        s = json.loads(json.dumps(best.get("settings") or default_settings()))
        s["overrides"] = {}
        return repair_settings(s)
    return None


def repair_settings(s):
    """Make sure the process and filaments suit the printer (an old project may not)."""
    try:
        if not machine_record(s.get("printer")):
            return default_settings()
        mach, processes, filaments = choices_for(s["printer"])
        if s.get("process") not in {p["name"] for p in processes}:
            s["process"] = mach.get("default_process") or (processes[0]["name"] if processes else DEFAULT_PROCESS)
        names = {p["name"] for p in filaments}
        fallback = (mach.get("default_filaments") or [DEFAULT_FILAMENT])[0]
        for i, f in enumerate(s.get("filaments") or []):
            if f.get("name") not in names:
                f["name"] = fallback
        if not s.get("filaments"):
            s["filaments"] = [{"name": fallback, "color": SLOT_COLORS[0]}]
    except Exception:
        log("couldn't check settings", traceback.format_exc())
    return s


def paint_path(pid, oid):
    if not re.fullmatch(r"[a-f0-9]{10}", oid or ""):
        raise KeyError(oid)
    return os.path.join(pdir(pid), "paint", oid + ".json")


def load_paint(pid, oid):
    try:
        with open(paint_path(pid, oid)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def clean_paint(data):
    """Keep only {"supports"|"seam": {triangle index: OrcaSlicer code}}."""
    out = {}
    for layer in ("supports", "seam"):
        items = (data or {}).get(layer) or {}
        if not isinstance(items, dict):
            raise ValueError("Bad paint data")
        good = {}
        for k, v in items.items():
            if not (isinstance(k, str) and k.isdigit() and isinstance(v, str) and PAINT_RE.fullmatch(v)):
                raise ValueError("Bad paint data")
            if v.strip("0"):
                good[k] = v
        if good:
            out[layer] = good
    return out


def list_projects():
    out = []
    if not os.path.isdir(PROJECTS):
        return out
    for pid in os.listdir(PROJECTS):
        try:
            p = load_project(pid)
        except (KeyError, OSError, ValueError):
            continue
        out.append({
            "id": p["id"], "name": p["name"], "updated": p.get("updated", 0),
            "objects": len(p.get("objects", [])),
            "thumb": os.path.exists(os.path.join(PROJECTS, pid, "thumb.png")),
            "slice": (p.get("slice") or {}).get("summary"),
            "plates": p["plates"],
        })
    out.sort(key=lambda p: p["updated"], reverse=True)
    return out


def clean_name(raw):
    name = os.path.basename((raw or "").replace("\\", "/")).strip()
    name = re.sub(r"[^\w.\- ()]+", "_", name)
    return name[:120] or "model.stl"


def meshes_from_file(filename, data, work):
    """Return [(object name, normalized vertices, size)] for an uploaded file."""
    root, ext = os.path.splitext(filename)
    ext = ext.lower()
    if ext not in MODEL_EXTS:
        raise ValueError("Open an STL, 3MF, OBJ, STEP, AMF or ZIP file")
    if ext == ".stl":
        verts = read_stl(data)
        if not len(verts):
            raise ValueError("This file has no triangles")
        v, size = normalize(verts)
        return [(root, v, size)]
    if ext == ".zip":
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            members = [m for m in z.infolist() if not m.is_dir()
                       and os.path.splitext(m.filename)[1].lower() in MODEL_EXTS - {".zip"}
                       and not os.path.basename(m.filename).startswith(".")
                       and "__MACOSX" not in m.filename]
            if not members:
                raise ValueError("This ZIP has no 3D models in it")
            if sum(m.file_size for m in members) > MAX_UPLOAD * 3:
                raise ValueError("This ZIP is too large")
            for m in members[:50]:
                out += meshes_from_file(os.path.basename(m.filename), z.read(m), work)
        return out
    # 3MF, OBJ, STEP, AMF: let OrcaSlicer read it and write plain meshes.
    src = os.path.join(work, "input" + ext)
    with open(src, "wb") as f:
        f.write(data)
    outdir = os.path.join(work, "stls")
    os.makedirs(outdir, exist_ok=True)
    proc, result = run_orca(["--allow-newer-file", "--arrange", "0", "--export-stls", outdir, src], work, timeout=600)
    files = sorted(fn for fn in os.listdir(outdir) if fn.lower().endswith(".stl"))
    if not files:
        raise ValueError("Couldn't read this file: " + orca_problem(proc, result))
    out = []
    for fn in files:
        with open(os.path.join(outdir, fn), "rb") as f:
            verts = read_stl(f.read())
        if not len(verts):
            continue
        v, size = normalize(verts)
        m = re.match(r"obj_(\d+)_", fn)
        label = root if len(files) == 1 else f"{root} {m.group(1) if m else len(out) + 1}"
        out.append((label, v, size))
    return out


MAX_SLOTS = 4      # the CC2's CANVAS has 4; the app's filament list goes up to 4 too


def filament_for_type(printer, ftype, fallback):
    """A filament preset of this type (PLA, PETG, ...) that suits the printer."""
    if not ftype:
        return fallback
    try:
        _mach, _procs, fils = choices_for(printer)
    except Exception:
        return fallback
    want = ftype.strip().upper()
    for f in fils:
        if (f.get("type") or "").upper() == want:
            return f["name"]
    return fallback


def add_3mf(project, filename, data, fresh):
    """Import a Bambu Studio / OrcaSlicer / MakerWorld 3MF keeping its plates, layout, parts
    in different filaments, filament colours and painted supports/seams. Returns (added, notes)."""
    r = read_3mf(data)
    root = os.path.splitext(filename)[0]
    notes = []
    settings = project["settings"]
    fils = settings.setdefault("filaments", [])
    used = sorted({p["extruder"] for o in r["objects"] for p in o["parts"]})
    if used and used[-1] > MAX_SLOTS:
        notes.append(f"This model uses {used[-1]} filaments; the app has {MAX_SLOTS}, "
                     f"so filaments {MAX_SLOTS + 1}+ were put on filament {MAX_SLOTS}.")
    need = min(MAX_SLOTS, used[-1] if used else 1)
    base_name = (fils[0]["name"] if fils else DEFAULT_FILAMENT)
    src = r["filaments"]
    if fresh and src:
        # take the file's colours and types for the filaments it uses
        new = []
        for i in range(need):
            f = src[i] if i < len(src) else {}
            new.append({"name": filament_for_type(settings.get("printer", ""), f.get("type"), base_name),
                        "color": (f.get("color") or SLOT_COLORS[i % len(SLOT_COLORS)])[:7].upper()})
        settings["filaments"] = new
    else:
        while len(fils) < need:
            f = src[len(fils)] if len(fils) < len(src) else {}
            fils.append({"name": filament_for_type(settings.get("printer", ""), f.get("type"), base_name),
                         "color": (f.get("color") or SLOT_COLORS[len(fils) % len(SLOT_COLORS)])[:7].upper()})
    nslots = max(1, len(settings["filaments"]))
    slot_of = lambda e: max(0, min(e - 1, nslots - 1))

    # Where the plates go: a new project takes the file's plates; adding to a project puts a
    # one-plate file on the open plate (placed by the app) and a bigger one on new plates.
    keep_layout = fresh or r["plates"] > 1
    if fresh:
        first_plate = 0
        project["plates"] = max(1, r["plates"])
    elif r["plates"] > 1:
        first_plate = project["plates"]
        project["plates"] = min(MAX_PLATES, project["plates"] + r["plates"])
    else:
        first_plate = project["plate"]

    # centre each plate's group on this printer's bed, keeping the spacing from the file
    try:
        bed = resolve(settings)["bed"]
    except Exception:
        bed = [[0, 0], [256, 0], [256, 256], [0, 256]]
    bx = (min(p[0] for p in bed) + max(p[0] for p in bed)) / 2
    by = (min(p[1] for p in bed) + max(p[1] for p in bed)) / 2
    boxes = {}
    for o in r["objects"]:
        lo, hi = bbox(o["verts"])
        o["box"] = (lo, hi)
        b = boxes.setdefault(o["plate"], [lo[0], lo[1], hi[0], hi[1]])
        b[0], b[1], b[2], b[3] = min(b[0], lo[0]), min(b[1], lo[1]), max(b[2], hi[0]), max(b[3], hi[1])
    shift = {k: (bx - (b[0] + b[2]) / 2, by - (b[1] + b[3]) / 2) for k, b in boxes.items()}

    added = []
    for o in r["objects"]:
        oid = uuid.uuid4().hex[:10]
        verts, size = normalize(o["verts"])
        lo, hi = o["box"]
        write_stl(os.path.join(PROJECTS, project["id"], "meshes", oid + ".stl"), verts)
        parts = [{"name": p["name"][:80], "slot": slot_of(p["extruder"]), "triangles": p["triangles"]}
                 for p in o["parts"]]
        main = max(parts, key=lambda p: p["triangles"])["slot"]
        plate = min(first_plate + o["plate"], project["plates"] - 1) if keep_layout else first_plate
        pos = None
        if keep_layout:
            dx, dy = shift[o["plate"]]
            pos = [round((lo[0] + hi[0]) / 2 + dx, 4), round((lo[1] + hi[1]) / 2 + dy, 4), 0]
        obj = {"id": oid, "name": (o["name"] or root)[:80], "mesh": oid + ".stl",
               "size": [round(v, 3) for v in size], "triangles": len(verts) // 9, "position": pos,
               "quaternion": [0, 0, 0, 1], "scale": [1, 1, 1], "slot": main, "plate": plate}
        if len(parts) > 1:
            obj["parts"] = parts
        paint = clean_paint({k: o["paint"].get(k, {}) for k in ("supports", "seam")})
        if paint:
            path = paint_path(project["id"], oid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(paint, f, separators=(",", ":"))
            obj["painted"] = True
        project["objects"].append(obj)
        added.append(obj)
    if r["skipped"]:
        notes.append(f"Left out {len(r['skipped'])} modifier/negative part{'s' if len(r['skipped']) > 1 else ''} "
                     "(the app can't use those yet).")
    if r["colors_painted"]:
        notes.append("This model has painted colours, which the app can't show or print yet: "
                     "those areas use the part's own filament.")
    if r["plates"] > 1:
        notes.append(f"Kept the file's {r['plates']} plates.")
    return added, notes


def add_models(project, filename, data, fresh=False):
    """Returns (added objects, notes for the user)."""
    if os.path.splitext(filename)[1].lower() == ".3mf":
        before = json.loads(json.dumps(project))
        try:
            added, notes = add_3mf(project, filename, data, fresh)
        except Exception as exc:   # an odd 3MF: let OrcaSlicer read it instead
            project.clear()
            project.update(before)
            log("3mf import fell back to OrcaSlicer:", exc if isinstance(exc, Bad3MF) else traceback.format_exc())
        else:
            for n in range(project["plates"]):
                drop_slice(project, n)
            save_project(project)
            return added, notes
    work = tempfile.mkdtemp(prefix="import-", dir=CACHE)
    try:
        meshes = meshes_from_file(filename, data, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    added = []
    for label, verts, size in meshes:
        oid = uuid.uuid4().hex[:10]
        write_stl(os.path.join(PROJECTS, project["id"], "meshes", oid + ".stl"), verts)
        obj = {"id": oid, "name": label[:80], "mesh": oid + ".stl", "size": [round(s, 3) for s in size],
               "triangles": len(verts) // 9, "position": None, "quaternion": [0, 0, 0, 1],
               "scale": [1, 1, 1], "slot": 0, "plate": project["plate"]}
        project["objects"].append(obj)
        added.append(obj)
    if not added:
        raise ValueError("No models found in this file")
    drop_slice(project, project["plate"])
    save_project(project)
    return added, []


# ---- auto orient -------------------------------------------------------------

orient_lock = threading.Lock()


def rotation_of(transform):
    """3MF transform "m00 m01 m02 m10 ... m32" (row vectors) -> 3x3 rotation for column vectors."""
    m = [float(v) for v in transform.split()]
    if len(m) != 12:
        raise ValueError("bad transform")
    return [[m[0], m[3], m[6]], [m[1], m[4], m[7]], [m[2], m[5], m[8]]]


def matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def quaternion_of(r):
    """3x3 rotation -> [x, y, z, w] (three.js order)."""
    t = r[0][0] + r[1][1] + r[2][2]
    if t > 0:
        s = math.sqrt(t + 1) * 2
        q = [(r[2][1] - r[1][2]) / s, (r[0][2] - r[2][0]) / s, (r[1][0] - r[0][1]) / s, s / 4]
    elif r[0][0] > r[1][1] and r[0][0] > r[2][2]:
        s = math.sqrt(1 + r[0][0] - r[1][1] - r[2][2]) * 2
        q = [s / 4, (r[0][1] + r[1][0]) / s, (r[0][2] + r[2][0]) / s, (r[2][1] - r[1][2]) / s]
    elif r[1][1] > r[2][2]:
        s = math.sqrt(1 + r[1][1] - r[0][0] - r[2][2]) * 2
        q = [(r[0][1] + r[1][0]) / s, s / 4, (r[1][2] + r[2][1]) / s, (r[0][2] - r[2][0]) / s]
    else:
        s = math.sqrt(1 + r[2][2] - r[0][0] - r[1][1]) * 2
        q = [(r[0][2] + r[2][0]) / s, (r[1][2] + r[2][1]) / s, s / 4, (r[1][0] - r[0][1]) / s]
    n = math.sqrt(sum(v * v for v in q)) or 1
    return [round(v / n, 6) for v in q]


def auto_orient(pid, oid):
    """Let OrcaSlicer pick the best way up for one model (its --orient, as in the desktop app).
    Returns the rotation from the stored mesh as a quaternion."""
    project = load_project(pid)
    obj = next((o for o in project["objects"] if o["id"] == oid), None)
    if obj is None:
        raise KeyError(oid)
    work = tempfile.mkdtemp(prefix="orient-", dir=CACHE)
    try:
        shutil.copyfile(os.path.join(pdir(pid), "meshes", obj["mesh"]), os.path.join(work, "model.stl"))
        with orient_lock:
            proc, result = run_orca(["--orient", "1", "--arrange", "0", "--export-3mf", "out.3mf", "model.stl"],
                                    work, timeout=180)
        out = os.path.join(work, "out.3mf")
        if not os.path.exists(out):
            raise ValueError("Auto orient didn't work: " + orca_problem(proc, result))
        with zipfile.ZipFile(out) as z:
            model = z.read("3D/3dmodel.model").decode("utf-8", "replace")
        r = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        item = re.search(r"<item\b[^>]*\btransform=\"([^\"]+)\"", model)
        comp = re.search(r"<component\b[^>]*\btransform=\"([^\"]+)\"", model)
        if item:
            r = rotation_of(item.group(1))
        if comp:
            r = matmul(r, rotation_of(comp.group(1)))
        return quaternion_of(r)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---- slicing ---------------------------------------------------------------

def multi_part(obj):
    """A model whose parts use different filaments (from a multi-colour 3MF)."""
    parts = obj.get("parts") or []
    return len(parts) > 1 and len({int(p.get("slot", 0)) for p in parts}) > 1


def start_slice(pid, plate, thumb_png):
    job = jobs.get(pid)
    if job and job["state"] in ("waiting", "slicing"):
        if job.get("plate", 0) != plate:
            raise ValueError(f"Plate {job.get('plate', 0) + 1} is still slicing. Wait for it to finish.")
        return job
    job = {"state": "waiting", "started": time.time(), "message": "Waiting for the slicer", "plate": plate}
    jobs[pid] = job
    threading.Thread(target=slice_job, args=(pid, plate, job, thumb_png), daemon=True).start()
    return job


def slice_job(pid, plate, job, thumb_png):
    try:
        with slice_lock:
            job.update(state="slicing", message="Preparing models", sliced_at=time.time())
            with project_lock(pid):
                project = load_project(pid)
            on_plate = [o for o in project["objects"] if o["plate"] == plate]
            if not on_plate:
                raise ValueError("Add a model to this plate first")
            base = pdir(pid)
            work = os.path.join(base, "slice-work")
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(os.path.join(work, "out"))
            files, slots, painted = [], [], []
            nslots = max(1, len(project["settings"].get("filaments") or []))
            use_3mf = any(o.get("painted") or multi_part(o) for o in on_plate)
            for i, obj in enumerate(on_plate):
                if obj.get("position") is None:
                    raise ValueError(f"“{obj['name']}” has no place on the plate yet")
                with open(os.path.join(base, "meshes", obj["mesh"]), "rb") as f:
                    verts = read_stl(f.read())
                baked = transform(verts, matrix(obj["position"], obj["quaternion"], obj["scale"]))
                slot = min(int(obj.get("slot", 0)), nslots - 1) + 1
                if use_3mf:
                    parts = None
                    if multi_part(obj):
                        parts = [(int(pt["triangles"]), min(int(pt.get("slot", 0)), nslots - 1) + 1)
                                 for pt in obj["parts"]]
                    painted.append({"name": obj["name"], "verts": baked, "paint": load_paint(pid, obj["id"]),
                                    "slot": slot, "parts": parts})
                else:
                    fn = f"{i + 1:02d}_{safe_file(obj['name'])}.stl"
                    write_stl(os.path.join(work, fn), baked)
                    files.append(fn)
                    slots.append(str(slot))

            job["message"] = "Slicing"
            m, p, fils = app_presets(project["settings"])
            args = ["--load-settings", f"{m};{p}", "--load-filaments", ";".join(fils)]
            if use_3mf:   # painted supports/seams travel inside a 3MF, which also names each object's filament
                write_3mf(os.path.join(work, "plate.3mf"), painted)
                files = ["plate.3mf"]
            else:
                args += ["--load-filament-ids", ",".join(slots)]
            args += ["--arrange", "0", "--orient", "0", "--slice", "0", "--export-statistics",
                     "--outputdir", os.path.join(work, "out")] + files
            proc, result = run_orca(args, work, timeout=SLICE_TIMEOUT)
            gcode = os.path.join(work, "out", "plate_1.gcode")
            if result.get("return_code", proc.returncode) != 0 or not os.path.exists(gcode):
                raise ValueError(orca_problem(proc, result))

            job["message"] = "Building preview"
            colors = [(f.get("color") or SLOT_COLORS[i % 4]).upper()
                      for i, f in enumerate(project["settings"].get("filaments") or [])]
            finish_gcode(gcode, thumb_png, 144, colors)
            out = out_dir(pid, plate)
            shutil.rmtree(out, ignore_errors=True)
            os.makedirs(out)
            final = os.path.join(out, "plate.gcode")
            shutil.move(gcode, final)
            nseg, nlayers = build_preview(final, os.path.join(out, "preview.bin"))
            stats = {}
            spath = os.path.join(work, "out", "plate_1.statistics.json")
            if os.path.exists(spath):
                with open(spath) as f:
                    stats = json.load(f)
            g = gcode_summary(final)
            summary = make_summary(stats, g, nlayers)
            warnings = [w.get("message") or w.get("class") or str(w) if isinstance(w, dict) else str(w)
                        for w in result.get("warnings") or []]
            for sp in result.get("sliced_plates") or []:
                if sp.get("warning_message"):
                    warnings.append(sp["warning_message"])
            shutil.rmtree(work, ignore_errors=True)

            with project_lock(pid):
                project = load_project(pid)
                if plate < project["plates"]:
                    project["slices"][str(plate)] = {
                        "summary": summary, "warnings": warnings, "segments": nseg, "at": time.time(),
                        "file": download_name(project, plate), "printer": project["settings"].get("printer", "")}
                    save_project(project)
            job.update(state="done", message="Done", summary=summary, warnings=warnings,
                       seconds=round(time.time() - job["sliced_at"], 1))
    except subprocess.TimeoutExpired:
        job.update(state="error", message="Slicing took too long and was stopped")
    except Exception as exc:
        log("slice failed", traceback.format_exc())
        job.update(state="error", message=str(exc) or "Slicing failed")


# ---- inbox: files sent from other apps (iOS Share menu shortcut) -------------

INBOX_FILE = os.path.join(DATA, "inbox.json")


def inbox_key(reset=False):
    """A private key for the inbox address, separate from the login, so the Shortcut never
    holds the password. Reset makes the old address stop working."""
    key = None
    if not reset:
        try:
            with open(INBOX_FILE) as f:
                key = json.load(f).get("key")
        except (OSError, ValueError):
            pass
    if not key:
        key = base64.urlsafe_b64encode(os.urandom(18)).decode()
        fd = os.open(INBOX_FILE + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"key": key}, f)
        os.replace(INBOX_FILE + ".tmp", INBOX_FILE)
    return key


def split_multipart(ctype, data):
    """First file in a multipart/form-data body -> (filename, bytes), or None."""
    m = re.search(r'boundary="?([^";]+)"?', ctype)
    if not m:
        return None
    sep = b"--" + m.group(1).encode()
    for chunk in data.split(sep)[1:]:
        if chunk.startswith(b"--"):
            break
        head, _, body = chunk.partition(b"\r\n\r\n")
        disp = re.search(rb'filename\*?=(?:UTF-8\'\')?"?([^"\r\n;]*)"?', head, re.I)
        if disp is None:
            continue
        if body.endswith(b"\r\n"):
            body = body[:-2]
        name = unquote(disp.group(1).decode("utf-8", "replace"))
        return name, body
    return None


def sniff_name(data):
    """A file name with the right extension for a file sent without one."""
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if any(n.lower().endswith(".model") for n in z.namelist()):
                    return "Shared model.3mf"
        except zipfile.BadZipFile:
            pass
        return "Shared model.zip"
    head = data[:2000].lstrip()
    if head.startswith(b"ISO-10303-21"):
        return "Shared model.step"
    if len(data) >= 84 and 84 + struct.unpack_from("<I", data, 80)[0] * 50 == len(data) or head.startswith(b"solid"):
        return "Shared model.stl"
    if re.search(rb"^v\s", head, re.M):
        return "Shared model.obj"
    return "Shared model.stl"


# ---- send to printer (Elegoo Centauri Carbon 2) ------------------------------

PRINTER_FILE = os.path.join(DATA, "printer.json")


def printer_config():
    try:
        with open(PRINTER_FILE) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {"host": os.environ.get("PRINTER_HOST", "")}
    if not cfg.get("client_id"):   # one fixed name, so the printer sees one app, not a new one each time
        cfg["client_id"] = "1_PC_" + str(uuid.uuid4().int % 9000 + 1000)
        write_printer_config(cfg)
    return cfg


def write_printer_config(cfg):
    tmp = PRINTER_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PRINTER_FILE)


def save_printer_config(data):
    cfg = printer_config()
    if "host" in data:
        host = str(data["host"]).strip().replace("http://", "").rstrip("/")
        if host and not re.fullmatch(r"[A-Za-z0-9.\-]+(:\d+)?", host):
            raise ValueError("That doesn't look like an IP address")
        cfg["host"] = host
    if "access_code" in data:
        cfg["access_code"] = str(data["access_code"]).strip()[:64]
    write_printer_config(cfg)
    return cfg


def public_printer(cfg):
    return {"host": cfg.get("host", ""), "has_code": bool(cfg.get("access_code"))}


def start_print_job(pid, plate, options):
    project = load_project(pid)
    src = os.path.join(out_dir(pid, plate), "plate.gcode")
    sliced = project["slices"].get(str(plate))
    if not sliced or not os.path.exists(src):
        raise ValueError("Slice the plate first")
    printer = sliced.get("printer") or project["settings"].get("printer", "")
    if "centauri carbon 2" not in printer.lower():
        raise ValueError(f"This plate was sliced for {printer or 'another printer'}, not the Centauri Carbon 2. "
                         "Pick the CC2 in Print settings and slice again.")
    if print_jobs.get(pid, {}).get("state") == "sending":
        raise ValueError("Already sending this plate")
    name = re.sub(r"[^\w.\- ()]+", "_", sliced["file"]).strip() or "print.gcode"
    if not name.lower().endswith(".gcode"):
        name += ".gcode"
    job = {"state": "sending", "stage": "connect", "fraction": 0, "file": name,
           "start": bool(options.get("start", True)), "plate": plate}
    print_jobs[pid] = job

    def progress(stage, fraction):
        job["stage"], job["fraction"] = stage, round(fraction, 3)

    def run():
        try:
            with printer_lock:
                elegoo.send(printer_config(), src, name,
                            start=job["start"], level=bool(options.get("level")),
                            plate=options.get("plate", "A"), timelapse=bool(options.get("timelapse")),
                            slot_map=options.get("slot_map") or [], progress=progress)
            job.update(state="done", stage="done", fraction=1)
            log("print", "sent", name, "and started" if job["start"] else "(upload only)")
        except elegoo.PrinterError as exc:
            job.update(state="error", error=str(exc.args[0]))
        except Exception as exc:
            log("error", traceback.format_exc())
            job.update(state="error", error=f"Something went wrong: {exc}")

    threading.Thread(target=run, daemon=True).start()
    return job


def make_summary(stats, g, nlayers):
    s = stats.get("summary") or {}
    fils = []
    for f in s.get("filaments") or []:
        fils.append({"slot": f.get("id"), "grams": round(f.get("weight", 0), 2),
                     "meters": round(f.get("length", 0) / 1000, 2), "cost": round(f.get("cost", 0), 2)})
    grams = sum(f["grams"] for f in fils) if fils else float(g.get("total filament used [g]", 0) or 0)
    return {
        "time": round(s.get("time", 0)) or parse_duration(g.get("estimated printing time (normal mode)", "")),
        "grams": round(grams, 2),
        "meters": round(sum(f["meters"] for f in fils), 2),
        "cost": round(s.get("filament_cost", sum(f["cost"] for f in fils)), 2),
        "layers": s.get("layer_count") or nlayers,
        "filament_changes": s.get("filament_changes", 0),
        "filaments": fils,
    }


def parse_duration(text):
    total = 0
    for num, unit in re.findall(r"(\d+)\s*([dhms])", text):
        total += int(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    return total


def download_name(project, plate=0):
    base = re.sub(r"[^\w\- ]+", "", project["name"]).strip().replace(" ", "_") or "print"
    more = f"_plate{plate + 1}" if project["plates"] > 1 else ""
    return f"{base[:60]}{more}.gcode"


# ---- HTTP ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "SlicerApp/1.0"
    protocol_version = "HTTP/1.1"

    def send_json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype, download=None, cache=False):
        if not os.path.exists(path):
            return self.send_json(404, {"error": "Not found"})
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, max-age=31536000, immutable" if cache else "no-store")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1024 * 1024)

    def authorized(self):
        got = self.headers.get("Authorization", "")
        if not got:
            # Downloads opened as links can't send a header; they pass it in the query.
            got = parse_qs(urlparse(self.path).query).get("auth", [""])[0]
        if USER and PASSWORD and hmac.compare_digest(got.encode(), EXPECTED.encode()):
            return True
        self.send_json(401, {"error": "Wrong user name or password"})
        return False

    def body(self, limit=MAX_UPLOAD):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > limit:
            self.rfile.read(0)
            raise ValueError(f"File must be under {limit // 1048576} MB")
        data = b""
        while len(data) < length:
            chunk = self.rfile.read(min(1024 * 1024, length - len(data)))
            if not chunk:
                raise ValueError("Upload cut off, please try again")
            data += chunk
        return data

    def json_body(self):
        try:
            return json.loads(self.body(20 * 1024 * 1024) or b"{}")
        except json.JSONDecodeError:
            raise ValueError("Bad request")

    def route(self, method):
        url = urlparse(self.path)
        path = unquote(url.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if not path.startswith("/api/app/"):
            return self.send_json(404, {"error": "Not found"})
        if path.rstrip("/") == "/api/app/inbox" and method == "POST":
            return self.inbox(q)
        if not self.authorized():
            return
        parts = path[len("/api/app/"):].strip("/").split("/")
        try:
            return self.dispatch(method, parts, q)
        except KeyError:
            return self.send_json(404, {"error": "Project not found"})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            log("error", traceback.format_exc())
            return self.send_json(500, {"error": f"Server error: {exc}"})

    def inbox(self, q):
        """POST /api/app/inbox?key=...&site=...: a model sent from the iOS Share menu (Shortcuts
        "Get contents of URL", body = form with a file, or the file itself). Makes a project and
        answers {"id", "open": link to it in the app}."""
        if not hmac.compare_digest((q.get("key") or "").encode(), inbox_key().encode()):
            return self.send_json(403, {"error": "This inbox address is wrong or was reset. Copy it again from the app menu."})
        try:
            data = self.body()
            ctype = self.headers.get("Content-Type", "")
            name = None
            if ctype.lower().startswith("multipart/form-data"):
                got = split_multipart(ctype, data)
                if not got:
                    raise ValueError("No file was sent")
                name, data = got
            if not data:
                raise ValueError("No file was sent")
            name = clean_name(name or q.get("name") or sniff_name(data))
            if os.path.splitext(name)[1].lower() not in MODEL_EXTS:
                name = clean_name(os.path.splitext(name)[0] + os.path.splitext(sniff_name(data))[1])
            project = new_project(os.path.splitext(name)[0][:80])
            try:
                with project_lock(project["id"]):
                    _added, notes = add_models(project, name, data, fresh=True)
            except Exception:
                shutil.rmtree(os.path.join(PROJECTS, project["id"]), ignore_errors=True)
                raise
            site = q.get("site") or ""
            if not re.fullmatch(r"https?://[\w.\-\[\]:]+", site):
                site = ""
            log("inbox", "new project", project["id"], name)
            return self.send_json(200, {"id": project["id"], "name": project["name"], "notes": notes,
                                        "open": f"{site}/app/#p/{project['id']}"})
        except ValueError as exc:
            return self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            log("error", traceback.format_exc())
            return self.send_json(500, {"error": f"Server error: {exc}"})

    def dispatch(self, method, parts, q):
        head = parts[0]
        if head == "inbox-key":
            return self.send_json(200, {"key": inbox_key(reset=method == "POST")})
        if head == "status" and method == "GET":
            return self.send_json(200, {"ok": True, "orca": catalog().get("version")})

        if head == "catalog" and method == "GET":
            cat = catalog()
            mach, processes, filaments = choices_for(q.get("printer") or DEFAULT_PRINTER)
            slim = lambda items, keys: [{k: p[k] for k in keys if k in p} for p in items]
            return self.send_json(200, {
                "version": cat.get("version"),
                "printers": slim(cat["machine"], ("name", "vendor", "model", "nozzle", "user")),
                "processes": slim(processes, ("name", "vendor", "user")),
                "filaments": slim(filaments, ("name", "vendor", "family", "type", "user")),
                "printer_defaults": {"process": mach.get("default_process"),
                                     "filaments": mach.get("default_filaments") or []},
                "defaults": {"printer": DEFAULT_PRINTER, "process": DEFAULT_PROCESS, "filament": DEFAULT_FILAMENT},
            })

        if head == "resolve" and method == "POST":
            return self.send_json(200, resolve(self.json_body()))

        if head == "printer":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "" and method == "GET":
                return self.send_json(200, public_printer(printer_config()))
            if sub == "" and method == "PUT":
                return self.send_json(200, public_printer(save_printer_config(self.json_body())))
            if sub == "camera.jpg" and method == "GET":
                host = printer_config().get("host")
                if not host:
                    raise ValueError("Add your printer's IP address first")
                try:
                    jpeg = camera.snapshot(host)
                except CameraError as exc:
                    return self.send_json(503, {"error": str(exc)})
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpeg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(jpeg)
                return
            if sub == "camera" and method == "GET":
                host = printer_config().get("host")
                if not host:
                    raise ValueError("Add your printer's IP address first")
                try:   # wait for the first picture so a broken camera gives a clear error
                    camera.snapshot(host)
                except CameraError as exc:
                    return self.send_json(503, {"error": str(exc)})
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                try:
                    for jpeg in camera.frames(host):
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, CameraError, OSError):
                    pass
                self.close_connection = True
                return
            if sub == "control" and method == "POST":
                action = str(self.json_body().get("action", ""))
                if not printer_lock.acquire(timeout=5):
                    raise ValueError("The app is busy talking to the printer, try again")
                try:
                    return self.send_json(200, elegoo.control(printer_config(), action))
                except elegoo.PrinterError as exc:
                    raise ValueError(str(exc.args[0]))
                finally:
                    printer_lock.release()
            if sub == "status" and method == "GET":
                if not printer_lock.acquire(timeout=1):
                    return self.send_json(200, {"text": "Sending…", "busy": True, "trays": [], "sending": True})
                try:
                    return self.send_json(200, elegoo.status(printer_config()))
                except elegoo.PrinterError as exc:
                    return self.send_json(200, {"error": str(exc.args[0])})
                finally:
                    printer_lock.release()

        if head == "projects":
            if len(parts) == 1:
                if method == "GET":
                    return self.send_json(200, {"projects": list_projects()})
                if method == "POST":
                    name = clean_name(q.get("name", ""))
                    data = self.body()
                    title = q.get("title") or os.path.splitext(name)[0]
                    project = new_project(title[:80])
                    try:
                        with project_lock(project["id"]):
                            _added, notes = add_models(project, name, data, fresh=True)
                    except Exception:
                        shutil.rmtree(os.path.join(PROJECTS, project["id"]), ignore_errors=True)
                        raise
                    return self.send_json(200, dict(load_project(project["id"]), notes=notes))
            pid = parts[1]
            base = pdir(pid)
            sub = parts[2] if len(parts) > 2 else ""
            if sub == "" and method == "GET":
                project = load_project(pid)
                project["job"] = jobs.get(pid)
                return self.send_json(200, project)
            if sub == "" and method == "PUT":
                data = self.json_body()
                with project_lock(pid):
                    project = load_project(pid)
                    dirty = set()          # plates whose slice no longer matches
                    if "name" in data:
                        project["name"] = str(data["name"])[:80] or project["name"]
                    if "settings" in data:
                        if data["settings"] != project["settings"]:
                            dirty.update(range(project["plates"]))
                        project["settings"] = data["settings"]
                    if "plates" in data:
                        n = max(1, min(MAX_PLATES, int(data["plates"])))
                        if n < project["plates"]:   # a plate was removed and the rest renumbered
                            dirty.update(range(project["plates"]))
                        project["plates"] = n
                    if "plate" in data:
                        project["plate"] = int(data["plate"])
                    if "objects" in data:
                        by_id = {o["id"]: o for o in project["objects"]}
                        new = []
                        for o in data["objects"]:
                            if o.get("id") in by_id:
                                cur = by_id[o["id"]]
                            elif o.get("copy_of") in by_id and re.fullmatch(r"[a-f0-9]{10}", o.get("id") or ""):
                                cur = dict(by_id[o["copy_of"]], id=o["id"])   # a copy shares the mesh file
                                if cur.get("painted"):
                                    os.makedirs(os.path.join(base, "paint"), exist_ok=True)
                                    shutil.copyfile(paint_path(pid, o["copy_of"]), paint_path(pid, o["id"]))
                            else:
                                continue
                            before = {k: cur.get(k) for k in ("position", "quaternion", "scale", "slot", "plate")}
                            before["parts"] = [pt.get("slot") for pt in cur.get("parts") or []]
                            if o.get("id") not in by_id:
                                before = None
                            for k in ("position", "quaternion", "scale", "slot", "name", "plate"):
                                if k in o:
                                    cur[k] = o[k]
                            if isinstance(o.get("part_slots"), list) and cur.get("parts") \
                                    and len(o["part_slots"]) == len(cur["parts"]):
                                cur["parts"] = [dict(pt, slot=int(sl)) for pt, sl in zip(cur["parts"], o["part_slots"])]
                            cur["plate"] = max(0, min(project["plates"] - 1, int(cur.get("plate") or 0)))
                            if before is None or any(before[k] != cur.get(k) for k in before if k != "parts") \
                                    or before["parts"] != [pt.get("slot") for pt in cur.get("parts") or []]:
                                dirty.add(cur["plate"])
                                if before:
                                    dirty.add(before["plate"])
                            new.append(cur)
                        keep = {o["id"] for o in new}
                        for old in by_id:
                            if old not in keep:
                                dirty.add(by_id[old]["plate"])
                                try:
                                    os.remove(paint_path(pid, old))
                                except OSError:
                                    pass
                        in_use = {o["mesh"] for o in new}
                        for old in by_id.values():
                            if old["mesh"] not in in_use:
                                try:
                                    os.remove(os.path.join(base, "meshes", old["mesh"]))
                                except OSError:
                                    pass
                        project["objects"] = new
                    for n in dirty:
                        drop_slice(project, n)
                    save_project(project)
                return self.send_json(200, project)
            if sub == "delete" and method == "POST":
                if jobs.get(pid, {}).get("state") in ("waiting", "slicing"):
                    raise ValueError("Wait for slicing to finish first")
                shutil.rmtree(base, ignore_errors=True)
                jobs.pop(pid, None)
                return self.send_json(200, {"deleted": pid})
            if sub == "duplicate" and method == "POST":
                src = load_project(pid)
                copy = new_project(src["name"] + " copy")
                shutil.copytree(os.path.join(base, "meshes"), os.path.join(PROJECTS, copy["id"], "meshes"),
                                dirs_exist_ok=True)
                if os.path.exists(os.path.join(base, "thumb.png")):
                    shutil.copy2(os.path.join(base, "thumb.png"), os.path.join(PROJECTS, copy["id"], "thumb.png"))
                if os.path.isdir(os.path.join(base, "paint")):
                    shutil.copytree(os.path.join(base, "paint"), os.path.join(PROJECTS, copy["id"], "paint"),
                                    dirs_exist_ok=True)
                copy["objects"], copy["settings"] = src["objects"], src["settings"]
                copy["plates"], copy["plate"] = src["plates"], src["plate"]
                save_project(copy)
                return self.send_json(200, copy)
            if sub == "models" and method == "POST":
                name = clean_name(q.get("name", ""))
                data = self.body()
                with project_lock(pid):
                    project = load_project(pid)
                    added, notes = add_models(project, name, data)
                return self.send_json(200, {"added": added, "project": load_project(pid), "notes": notes})
            if sub == "paint" and len(parts) == 4:
                oid = parts[3]
                if method == "GET":
                    return self.send_json(200, load_paint(pid, oid))
                if method == "PUT":
                    paint = clean_paint(json.loads(self.body(64 * 1024 * 1024) or b"{}"))
                    with project_lock(pid):
                        project = load_project(pid)
                        obj = next((o for o in project["objects"] if o["id"] == oid), None)
                        if obj is None:
                            raise KeyError(oid)
                        path = paint_path(pid, oid)
                        os.makedirs(os.path.dirname(path), exist_ok=True)
                        if paint:
                            with open(path + ".tmp", "w") as f:
                                json.dump(paint, f, separators=(",", ":"))
                            os.replace(path + ".tmp", path)
                        elif os.path.exists(path):
                            os.remove(path)
                        obj["painted"] = bool(paint)
                        drop_slice(project, obj["plate"])
                        save_project(project)
                    return self.send_json(200, {"painted": bool(paint)})
            if sub == "orient" and method == "POST" and len(parts) == 4:
                return self.send_json(200, {"quaternion": auto_orient(pid, parts[3])})
            if sub == "mesh" and method == "GET" and len(parts) == 4:  # meshes never change, so they can be cached
                fn = os.path.basename(parts[3])
                return self.send_file(os.path.join(base, "meshes", fn), "model/stl", cache=True)
            if sub == "thumb":
                if method == "POST":
                    data = self.body(4 * 1024 * 1024)
                    if not data.startswith(b"\x89PNG"):
                        raise ValueError("Not a PNG picture")
                    with open(os.path.join(base, "thumb.png"), "wb") as f:
                        f.write(data)
                    return self.send_json(200, {"ok": True})
                return self.send_file(os.path.join(base, "thumb.png"), "image/png")
            if sub == "slice":
                if method == "POST":
                    data = self.json_body()
                    thumb = None
                    if (data.get("thumbnail") or "").startswith("data:image/png;base64,"):
                        thumb = base64.b64decode(data["thumbnail"].split(",", 1)[1])
                    project = load_project(pid)
                    plate = int(data.get("plate", project["plate"]))
                    if not 0 <= plate < project["plates"]:
                        raise ValueError("That plate doesn't exist any more")
                    return self.send_json(200, start_slice(pid, plate, thumb))
                project = load_project(pid)
                plate = plate_of(project, q)
                job = jobs.get(pid)
                if job and (job.get("plate", 0) != plate or
                            (job["state"] == "done" and str(plate) not in project["slices"])):
                    job = None
                if not job:
                    sliced = project["slices"].get(str(plate))
                    if sliced:
                        job = {"state": "done", "summary": sliced["summary"],
                               "warnings": sliced.get("warnings", []), "at": sliced.get("at")}
                    else:
                        job = {"state": "none"}
                job = dict(job)
                if job.get("state") == "slicing" and job.get("sliced_at"):
                    job["elapsed"] = round(time.time() - job["sliced_at"], 1)
                return self.send_json(200, job)
            if sub == "print":
                if method == "POST":
                    plate = plate_of(load_project(pid), q)
                    return self.send_json(200, start_print_job(pid, plate, self.json_body()))
                return self.send_json(200, print_jobs.get(pid) or {"state": "none"})
            if sub == "preview" and method == "GET":
                plate = plate_of(load_project(pid), q)
                return self.send_file(os.path.join(out_dir(pid, plate), "preview.bin"), "application/octet-stream")
            if sub == "gcode" and method == "GET":
                project = load_project(pid)
                plate = plate_of(project, q)
                name = (project["slices"].get(str(plate)) or {}).get("file") or "print.gcode"
                return self.send_file(os.path.join(out_dir(pid, plate), "plate.gcode"), "text/x.gcode", download=name)
            if sub == "save-to-prints" and method == "POST":
                project = load_project(pid)
                plate = plate_of(project, q)
                src = os.path.join(out_dir(pid, plate), "plate.gcode")
                sliced = project["slices"].get(str(plate))
                if not sliced or not os.path.exists(src):
                    raise ValueError("Slice the plate first")
                name = sliced["file"]
                root, ext = os.path.splitext(name)
                dst, n = os.path.join(PRINTS_DIR, name), 2
                while os.path.exists(dst):
                    dst = os.path.join(PRINTS_DIR, f"{root} ({n}){ext}")
                    n += 1
                shutil.copyfile(src, dst)
                try:   # same owner as files from the upload page
                    os.chown(dst, int(os.environ.get("PUID", "1000")), int(os.environ.get("PGID", "1000")))
                except (OSError, ValueError):
                    pass
                return self.send_json(200, {"saved": os.path.basename(dst)})
        return self.send_json(404, {"error": "Not found"})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def log_message(self, fmt, *args):
        if self.command == "GET" and ("/slice" in self.path or "/print" in self.path or "printer/" in self.path):
            return  # status polling would flood the log
        log(self.address_string(), re.sub(r"([?&](?:auth|key)=)[^&\s]+", r"\1***", fmt % args))


def main():
    if not (USER and PASSWORD):
        raise SystemExit("Set SLICER_USER and SLICER_PASSWORD in .env")
    for d in (PROJECTS, CACHE):
        os.makedirs(d, exist_ok=True)
    for fn in os.listdir(CACHE):
        if fn.startswith(("import-", "resolve-", "catalog-")) and os.path.isdir(os.path.join(CACHE, fn)):
            shutil.rmtree(os.path.join(CACHE, fn), ignore_errors=True)
    threading.Thread(target=catalog, daemon=True).start()   # warm up the profile list
    log(f"Slicer Station app on port {PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
